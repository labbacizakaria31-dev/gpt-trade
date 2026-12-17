import os
import base64
import logging
import re
from urllib.parse import urlencode
from urllib.request import Request, urlopen
from urllib.error import HTTPError, URLError

from flask import Flask, request, jsonify, send_from_directory
from openai import OpenAI
from dotenv import load_dotenv

load_dotenv()

logging.basicConfig(level=logging.INFO)
app = Flask(__name__, static_folder='.')
app.config['MAX_CONTENT_LENGTH'] = 8 * 1024 * 1024

INTERVALS = {
    '1m': '1min', '5m': '5min', '15m': '15min',
    '1h': '1h', '4h': '4h', '1d': '1day'
}
# Twelve Data symbols for the commodities in the bundled catalogue.
COMMODITY_SYMBOLS = {
    'OANDA:XAUUSD': 'XAU/USD', 'OANDA:XAGUSD': 'XAG/USD',
    'OANDA:XPTUSD': 'XPT/USD', 'OANDA:XPDUSD': 'XPD/USD',
    'TVC:USOIL': 'WTI', 'TVC:UKOIL': 'BRENT', 'NYMEX:NG1!': 'NATURALGAS',
    'COMEX:HG1!': 'COPPER', 'CBOT:ZC1!': 'CORN', 'CBOT:ZW1!': 'WHEAT',
    'CBOT:ZS1!': 'SOYBEAN', 'ICEUS:KC1!': 'COFFEE', 'ICEUS:CC1!': 'COCOA',
    'ICEUS:SB1!': 'SUGAR', 'ICEUS:CT1!': 'COTTON'
}


def json_error(message, status=400):
    return jsonify(error=message), status


def fetch_json(url, headers=None, timeout=18):
    req = Request(url, headers=headers or {'User-Agent': 'GPT-Trade-Educational/1.0'})
    try:
        with urlopen(req, timeout=timeout) as response:
            import json
            return json.loads(response.read().decode('utf-8'))
    except HTTPError as exc:
        detail = exc.read(500).decode('utf-8', 'replace')
        raise RuntimeError(f'مزود البيانات أعاد HTTP {exc.code}: {detail[:220]}')
    except (URLError, TimeoutError) as exc:
        raise RuntimeError('تعذر الاتصال بمزود البيانات. تحقق من الإنترنت.') from exc


def twelvedata_symbol(market, tv_symbol):
    if market == 'Forex':
        raw = tv_symbol.split(':', 1)[-1]
        if not re.fullmatch(r'[A-Z]{6}', raw):
            raise ValueError('رمز الفوركس غير معروف لهذا المزود.')
        return raw[:3] + '/' + raw[3:]
    if market == 'Stocks':
        raw = tv_symbol.split(':', 1)[-1]
        if not re.fullmatch(r'[A-Z0-9.\-]{1,20}', raw):
            raise ValueError('رمز السهم غير صالح.')
        return raw
    if market == 'Commodities':
        if tv_symbol in COMMODITY_SYMBOLS:
            return COMMODITY_SYMBOLS[tv_symbol]
        raise ValueError('هذا الأصل السلعي ليس له ربط بيانات في إعدادات النسخة الحالية.')
    raise ValueError('السوق غير مدعوم.')


@app.get('/')
def home():
    return send_from_directory('.', 'index.html')


@app.get('/api/health')
def health():
    return jsonify(
        ok=True,
        image_ai_configured=bool(os.getenv('OPENAI_API_KEY')),
        market_data_configured=bool(os.getenv('TWELVEDATA_API_KEY')),
        providers={'crypto': 'Binance public API', 'forex_stocks_commodities': 'Twelve Data API'}
    )


@app.get('/api/market-data')
def market_data():
    market = request.args.get('market', '')
    symbol = request.args.get('symbol', '')
    interval = request.args.get('interval', '1h')
    if market not in ('Crypto', 'Forex', 'Stocks', 'Commodities'):
        return json_error('اختر نوع سوق صحيحاً.')
    if not symbol or len(symbol) > 80:
        return json_error('رمز الأصل مفقود أو غير صالح.')
    if interval not in INTERVALS:
        return json_error('الإطار الزمني غير مدعوم.')
    try:
        if market == 'Crypto':
            # Binance spot symbols are accepted only in their explicit BASEQUOTE form.
            pair = symbol.split(':', 1)[-1]
            if not re.fullmatch(r'[A-Z0-9]{5,20}', pair):
                return json_error('رمز العملات الرقمية غير صالح.')
            params = urlencode({'symbol': pair, 'interval': interval, 'limit': 180})
            rows = fetch_json('https://api.binance.com/api/v3/klines?' + params)
            closes = [float(row[4]) for row in rows if row[4] is not None]
            source = 'Binance Spot'
        else:
            key = os.getenv('TWELVEDATA_API_KEY')
            if not key:
                return json_error('تحليل هذا السوق يحتاج مفتاح TWELVEDATA_API_KEY مضبوطاً على الخادم. راجع ملف .env.example وREADME.', 503)
            provider_symbol = twelvedata_symbol(market, symbol)
            query = {
                'symbol': provider_symbol,
                'interval': INTERVALS[interval],
                'outputsize': 180,
                'apikey': key,
                'format': 'JSON'
            }
            if market == 'Stocks' and ':' in symbol:
                query['exchange'] = symbol.split(':', 1)[0]
            params = urlencode(query)
            data = fetch_json('https://api.twelvedata.com/time_series?' + params)
            if data.get('status') == 'error' or 'values' not in data:
                message = data.get('message', 'لم يرجع مزود البيانات أسعاراً لهذا الرمز.')
                raise RuntimeError(str(message)[:300])
            closes = [float(row['close']) for row in reversed(data['values']) if row.get('close') not in (None, '')]
            source = 'Twelve Data'
        if len(closes) < 30:
            return json_error('البيانات المتاحة غير كافية لحساب المؤشرات لهذا الأصل والإطار الزمني.', 502)
        return jsonify(closes=closes, source=source, symbol=symbol, interval=interval)
    except ValueError as exc:
        return json_error(str(exc), 400)
    except Exception as exc:
        logging.exception('Market data request failed')
        return json_error(str(exc) or 'تعذر جلب بيانات السوق.', 502)


@app.errorhandler(413)
def too_large(_error):
    return json_error('حجم الصورة أكبر من 8MB.', 413)


@app.post('/api/analyze-image')
def analyze_image():
    key = os.getenv('OPENAI_API_KEY')
    if not key:
        return json_error('تحليل الصور غير مهيأ: اضبط OPENAI_API_KEY على الخادم.', 503)
    f = request.files.get('image')
    if not f or not f.filename:
        return json_error('لم يتم إرسال صورة. اختر صورة أو التقط صورة بالكاميرا.')
    data = f.read()
    if not data:
        return json_error('الملف المرسل فارغ.')
    if len(data) > 8 * 1024 * 1024:
        return json_error('حجم الصورة أكبر من 8MB.', 413)
    mime = (f.mimetype or '').lower()
    if mime not in ('image/jpeg', 'image/png', 'image/webp', 'image/gif'):
        return json_error('صيغة الصورة غير مدعومة. استخدم JPG أو PNG أو WEBP.', 415)
    market = request.form.get('market', 'غير محدد')[:80]
    asset = request.form.get('asset', 'غير محدد')[:120]
    timeframe = request.form.get('timeframe', 'غير محدد')[:40]
    b64 = base64.b64encode(data).decode('ascii')
    try:
        client = OpenAI(api_key=key)
        response = client.responses.create(
            model=os.getenv('OPENAI_VISION_MODEL', 'gpt-4.1-mini'),
            input=[{'role': 'user', 'content': [
                {'type': 'input_text', 'text': (
                    'حلل صورة الرسم البياني لأغراض تعليمية فقط وبالعربية. '
                    f'السوق: {market}، الأصل: {asset}، الإطار: {timeframe}. '
                    'صف فقط ما يمكن رؤيته بوضوح: نوع الرسم، الاتجاه المرئي، '
                    'الشموع أو المؤشرات المقروءة، ومستويات الدعم والمقاومة فقط إذا كانت واضحة. '
                    'اذكر العناصر غير المقروءة وحدود الثقة. لا تعطِ توصية استثمارية أو أمراً '
                    'بالشراء أو البيع، ولا تتنبأ بنتيجة صفقة ولا تخترع أرقاماً غير ظاهرة.'
                )},
                {'type': 'input_image', 'image_url': f'data:{mime};base64,{b64}'}
            ]}]
        )
        return jsonify(analysis=response.output_text or 'لم يرجع نموذج التحليل نصاً.')
    except Exception:
        logging.exception('Image analysis request failed')
        return json_error('تعذر إتمام تحليل الصورة. تحقق من مفتاح API والإنترنت وحالة الخدمة، ثم راجع سجل الخادم.', 502)


if __name__ == '__main__':
    app.run(host='0.0.0.0', port=int(os.getenv('PORT', '8000')), debug=False)

import os
import base64
import logging
import re
import json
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



def twelvedata_symbol(market, raw_symbol):
    """Convert a selected provider symbol to Twelve Data's symbol syntax."""
    raw = (raw_symbol or '').strip().upper()
    if ':' in raw:
        exchange, raw = raw.split(':', 1)
    else:
        exchange = ''
    if market == 'Forex':
        compact = raw.replace('/', '')
        if not re.fullmatch(r'[A-Z]{6}', compact):
            raise ValueError('رمز زوج الفوركس يجب أن يتكون من عملتين مثل EUR/USD.')
        return compact[:3] + '/' + compact[3:], ''
    if market == 'Stocks':
        if not re.fullmatch(r'[A-Z0-9.\-]{1,30}', raw):
            raise ValueError('رمز السهم غير صالح.')
        return raw, exchange
    if market == 'Commodities':
        known = COMMODITY_SYMBOLS.get(raw_symbol, COMMODITY_SYMBOLS.get(raw))
        if known:
            return known, ''
        if not re.fullmatch(r'[A-Z0-9./_\-]{1,35}', raw):
            raise ValueError('رمز السلعة غير صالح.')
        return raw, exchange
    raise ValueError('السوق غير مدعوم.')


def search_twelvedata_symbols(market, query, key):
    params = urlencode({'symbol': query, 'apikey': key, 'outputsize': 30})
    data = fetch_json('https://api.twelvedata.com/symbol_search?' + params)
    if data.get('status') == 'error':
        raise RuntimeError(str(data.get('message', 'تعذر البحث عن الأصول.'))[:250])
    results = []
    market_terms = {
        'Forex': ('forex', 'currency'),
        'Stocks': ('common stock', 'stock', 'etf', 'depositary receipt'),
        'Commodities': ('commodity', 'physical currency', 'energy', 'metal', 'future')
    }.get(market, ())
    for item in data.get('data', []):
        symbol = str(item.get('symbol') or '').strip()
        name = str(item.get('instrument_name') or symbol).strip()
        exchange = str(item.get('exchange') or '').strip()
        kind = str(item.get('instrument_type') or '').lower()
        if not symbol:
            continue
        # Keep category filtering conservative: providers label some instruments inconsistently.
        if market == 'Forex' and '/' not in symbol and not re.fullmatch(r'[A-Z]{6}', symbol):
            continue
        if market in ('Stocks', 'Commodities') and kind and not any(term in kind for term in market_terms):
            continue
        provider_symbol = symbol
        if market == 'Stocks' and exchange:
            tv_symbol = exchange.upper() + ':' + symbol
        elif market == 'Forex':
            tv_symbol = 'FX:' + symbol.replace('/', '')
        else:
            tv_symbol = (exchange.upper() + ':' if exchange else '') + symbol
        results.append({
            'name': name[:100],
            'provider_symbol': provider_symbol,
            'tv_symbol': tv_symbol,
            'exchange': exchange[:60],
            'type': str(item.get('instrument_type') or '')[:60]
        })
    return results[:30]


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



@app.get('/api/symbol-search')
def symbol_search():
    market = request.args.get('market', '')
    query = request.args.get('query', '').strip()
    if market not in ('Crypto', 'Forex', 'Stocks', 'Commodities'):
        return json_error('اختر سوقاً صحيحاً.')
    if len(query) < 1 or len(query) > 50:
        return json_error('اكتب اسم الأصل أو رمزه للبحث.')
    try:
        if market == 'Crypto':
            info = fetch_json('https://api.binance.com/api/v3/exchangeInfo')
            q = query.upper().replace('/', '')
            found = []
            for item in info.get('symbols', []):
                if item.get('status') != 'TRADING' or item.get('quoteAsset') not in ('USDT', 'USDC', 'BTC', 'ETH'):
                    continue
                sym = item.get('symbol', '')
                base_asset = item.get('baseAsset', '')
                if q not in sym and q not in base_asset:
                    continue
                found.append({
                    'name': f"{base_asset}/{item.get('quoteAsset')}",
                    'provider_symbol': sym,
                    'tv_symbol': 'BINANCE:' + sym,
                    'exchange': 'Binance',
                    'type': 'Spot'
                })
                if len(found) >= 30:
                    break
            return jsonify(results=found, source='Binance')
        key = os.getenv('TWELVEDATA_API_KEY')
        if not key:
            return json_error('البحث عن هذا السوق يحتاج TWELVEDATA_API_KEY في إعدادات Render.', 503)
        return jsonify(results=search_twelvedata_symbols(market, query, key), source='Twelve Data')
    except Exception as exc:
        logging.exception('Symbol search failed')
        return json_error(str(exc) or 'تعذر البحث عن الأصول.', 502)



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
            pair = symbol.split(':', 1)[-1].upper()
            if not re.fullmatch(r'[A-Z0-9]{5,25}', pair):
                return json_error('رمز العملات الرقمية غير صالح.')
            params = urlencode({'symbol': pair, 'interval': interval, 'limit': 180})
            rows = fetch_json('https://api.binance.com/api/v3/klines?' + params)
            closes = [float(row[4]) for row in rows if row[4] is not None]
            source = 'Binance Spot'
            latest_time = rows[-1][6] if rows else None
        else:
            key = os.getenv('TWELVEDATA_API_KEY')
            if not key:
                return json_error('لتحليل الفوركس والأسهم والسلع أضف TWELVEDATA_API_KEY في Render > Environment. لا يحتاج ذلك إلى OpenAI API.', 503)
            provider_symbol, exchange = twelvedata_symbol(market, symbol)
            query = {
                'symbol': provider_symbol,
                'interval': INTERVALS[interval],
                'outputsize': 180,
                'apikey': key,
                'format': 'JSON'
            }
            if exchange:
                query['exchange'] = exchange
            data = fetch_json('https://api.twelvedata.com/time_series?' + urlencode(query))
            if data.get('status') == 'error' or 'values' not in data:
                message = data.get('message', 'لم يرجع مزود البيانات أسعاراً لهذا الرمز.')
                raise RuntimeError(str(message)[:300])
            values = list(reversed(data['values']))
            closes = [float(row['close']) for row in values if row.get('close') not in (None, '')]
            source = 'Twelve Data'
            latest_time = values[-1].get('datetime') if values else None
        if len(closes) < 30:
            return json_error('البيانات المتاحة غير كافية لحساب المؤشرات لهذا الأصل والإطار الزمني.', 502)
        return jsonify(
            closes=closes,
            latest=float(closes[-1]),
            source=source,
            symbol=symbol,
            interval=interval,
            latest_time=latest_time
        )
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
                    'أنت محلل بصري للرسم البياني داخل محاكي تعليمي، وليس مستشاراً مالياً. '
                    f'السوق: {market}، الأصل: {asset}، الإطار: {timeframe}. '
                    'افحص الرسم الظاهر فقط. أعد JSON صالحاً فقط بالمفاتيح التالية: '
                    'direction (UP أو DOWN أو WAIT)، confidence (عدد صحيح 0 إلى 100)، '
                    'trend (وصف عربي قصير)، last_candle (وصف عربي أو غير واضح)، '
                    'pattern (نمط مرئي أو غير واضح)، quality (HIGH أو MEDIUM أو LOW)، '
                    'reason (سبب مختصر بالعربية)، limitations (حدود القراءة بالعربية). '
                    'اختر WAIT وثقة لا تتجاوز 35 إذا كانت الصورة ضبابية أو الرسم غير مقروء. '
                    'لا تخترع أسعاراً أو مؤشرات أو أرقاماً غير ظاهرة. هذا تصنيف بصري احتمالي '
                    'للتجربة فقط، وليس إشارة لتنفيذ صفقة أو ضماناً لاتجاه السعر.'
                )},
                {'type': 'input_image', 'image_url': f'data:{mime};base64,{b64}'}
            ]}]
        )
        output = response.output_text or ''
        cleaned = output.strip()
        if cleaned.startswith('```'):
            cleaned = cleaned.split('\n', 1)[-1]
            if cleaned.rstrip().endswith('```'):
                cleaned = cleaned.rstrip()[:-3].strip()
        try:
            result = json.loads(cleaned)
            if result.get('direction') not in ('UP', 'DOWN', 'WAIT'):
                result['direction'] = 'WAIT'
            result['confidence'] = max(0, min(100, int(result.get('confidence', 0))))
            return jsonify(analysis=result)
        except (ValueError, TypeError):
            return jsonify(analysis={
                'direction': 'WAIT', 'confidence': 0, 'trend': 'تعذر استخراج تصنيف منظم',
                'last_candle': 'غير محدد', 'pattern': 'غير محدد', 'quality': 'LOW',
                'reason': output[:1800] or 'لم يرجع نموذج التحليل نتيجة.',
                'limitations': 'لم تكن استجابة النموذج بتنسيق قابل للقراءة؛ أعد المحاولة بصورة أوضح.'
            })
    except Exception as exc:
        logging.exception('Image analysis request failed')
        # Keep provider details in server logs; never expose secrets to the browser.
        return json_error('فشل طلب تحليل الصورة من OpenAI. راجع Render > Logs للتفاصيل، وتأكد من صلاحية المفتاح والرصيد واسم النموذج.', 502)


if __name__ == '__main__':
    app.run(host='0.0.0.0', port=int(os.getenv('PORT', '8000')), debug=False)

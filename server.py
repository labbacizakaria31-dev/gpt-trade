import os
import base64
import logging
from urllib.parse import urlencode
from urllib.request import Request, urlopen
from urllib.error import HTTPError, URLError

from flask import Flask, request, jsonify, send_from_directory
from dotenv import load_dotenv

load_dotenv()
logging.basicConfig(level=logging.INFO)
app = Flask(__name__, static_folder='.')
app.config['MAX_CONTENT_LENGTH'] = 8 * 1024 * 1024

TWELVE_DATA_URL = 'https://api.twelvedata.com'
GDELT_DOC_URL = 'https://api.gdeltproject.org/api/v2/doc/doc'
NEWS_CACHE = {}
NEWS_CACHE_SECONDS = 180


def api_key():
    return os.getenv('TWELVE_DATA_API_KEY') or os.getenv('TWELVEDATA_API_KEY')


def request_json(url, timeout=18):
    req = Request(url, headers={'User-Agent': 'GPT-TRADE-PRO/1.0', 'Accept': 'application/json'})
    with urlopen(req, timeout=timeout) as response:
        import json
        return json.loads(response.read().decode('utf-8'))


def interval_for(value):
    mapping = {
        '1m': '1min', '5m': '5min', '15m': '15min',
        '1h': '1h', '4h': '4h', '1d': '1day'
    }
    if value not in mapping:
        raise ValueError('الإطار الزمني غير مدعوم.')
    return mapping[value]


def normalize_symbol(market, symbol):
    symbol = (symbol or '').strip()
    if not symbol:
        raise ValueError('رمز الأصل مطلوب.')
    if market == 'Crypto':
        if ':' in symbol:
            symbol = symbol.split(':', 1)[1]
        if '/' not in symbol and symbol.upper().endswith('USDT'):
            symbol = symbol[:-4] + '/USD'
        elif '/' not in symbol and symbol.upper().endswith('USD'):
            symbol = symbol[:-3] + '/USD'
    elif market == 'Forex':
        if symbol.startswith('FX:'):
            symbol = symbol[3:]
        if '/' not in symbol and len(symbol) == 6:
            symbol = symbol[:3] + '/' + symbol[3:]
    elif market == 'Commodities':
        aliases = {
            'OANDA:XAUUSD': 'XAU/USD', 'OANDA:XAGUSD': 'XAG/USD',
            'OANDA:XPTUSD': 'XPT/USD', 'OANDA:XPDUSD': 'XPD/USD',
            'TVC:USOIL': 'WTI/USD', 'TVC:UKOIL': 'BRENT/USD'
        }
        symbol = aliases.get(symbol, symbol)
        if ':' in symbol and symbol not in aliases:
            symbol = symbol.split(':', 1)[1]
    elif market == 'Stocks':
        if ':' in symbol:
            symbol = symbol.split(':', 1)[1]
    return symbol


@app.get('/')
def home():
    return send_from_directory('.', 'index.html')


@app.get('/api/health')
def health():
    return jsonify(status='ok', data_provider='Twelve Data', api_key_configured=bool(api_key()))


@app.get('/api/news')
def market_news():
    """Return source-linked news headlines; this endpoint does not score or interpret them."""
    import re
    import time

    market = request.args.get('market', 'Stocks')
    name = (request.args.get('name') or '').strip()[:80]
    raw_symbol = (request.args.get('symbol') or '').strip()[:80]
    if not name and not raw_symbol:
        return jsonify(error='حدد الأصل لعرض الأخبار المرتبطة به.'), 400

    def safe_term(value):
        value = re.sub(r'[^A-Za-z0-9 ._/-]', ' ', value)
        return ' '.join(value.split())[:50]

    safe_name = safe_term(name)
    safe_symbol = safe_term(raw_symbol.split(':')[-1])
    terms = []
    if safe_name:
        # Disambiguate the common Apple stock name from the fruit.
        if market == 'Stocks' and safe_name.lower() == 'apple':
            safe_name = 'Apple Inc'
        terms.append(f'"{safe_name}"')
    if safe_symbol and safe_symbol.lower() not in {x.lower().strip('"') for x in terms}:
        terms.append(f'"{safe_symbol}"')
    query = ' OR '.join(terms)
    if market == 'Forex':
        query = f'({query}) AND (forex OR currency OR "exchange rate")'
    elif market == 'Commodities':
        query = f'({query}) AND (commodity OR commodities OR market)'

    cache_key = (market, query)
    now = time.time()
    cached = NEWS_CACHE.get(cache_key)
    if cached and now - cached[0] < NEWS_CACHE_SECONDS:
        return jsonify(cached[1])

    params = urlencode({
        'query': query,
        'mode': 'ArtList',
        'format': 'json',
        'maxrecords': 10,
        'timespan': '7d',
        'sort': 'DateDesc'
    })
    try:
        data = request_json(f'{GDELT_DOC_URL}?{params}', timeout=22)
        articles = []
        for item in data.get('articles', []):
            url = item.get('url')
            title = item.get('title')
            if not isinstance(url, str) or not url.startswith(('https://', 'http://')) or not title:
                continue
            articles.append({
                'title': str(title)[:400],
                'url': url,
                'source': str(item.get('domain') or 'مصدر غير محدد')[:120],
                'observed_at': str(item.get('seendate') or ''),
                'language': str(item.get('language') or ''),
                'source_country': str(item.get('sourcecountry') or '')
            })
        result = {
            'articles': articles,
            'count': len(articles),
            'provider': 'GDELT DOC 2.0',
            'query': query,
            'note': 'تاريخ الرصد كما يورده GDELT، وليس بالضرورة وقت النشر الأصلي. افتح رابط المصدر للتحقق من التفاصيل.'
        }
        NEWS_CACHE[cache_key] = (now, result)
        return jsonify(result)
    except HTTPError as exc:
        logging.exception('GDELT news HTTP error')
        return jsonify(error=f'تعذر جلب الأخبار من GDELT (HTTP {exc.code}). حاول لاحقاً.'), 502
    except (URLError, TimeoutError):
        logging.exception('GDELT news connection error')
        return jsonify(error='تعذر الاتصال بمصدر الأخبار حالياً. حاول لاحقاً.'), 502
    except Exception as exc:
        logging.exception('GDELT news error')
        return jsonify(error='تعذر معالجة الأخبار حالياً.'), 502


@app.get('/api/market-data')
def market_data():
    key = api_key()
    if not key:
        return jsonify(error='مفتاح مزود البيانات غير مضبوط على الخادم. راجع متغير TWELVE_DATA_API_KEY في Render.'), 503
    market = request.args.get('market', 'Crypto')
    raw_symbol = request.args.get('symbol', '')
    interval = request.args.get('interval', '1m')
    try:
        symbol = normalize_symbol(market, raw_symbol)
        td_interval = interval_for(interval)
    except ValueError as exc:
        return jsonify(error=str(exc)), 400
    params = urlencode({'symbol': symbol, 'interval': td_interval, 'outputsize': 260, 'apikey': key, 'format': 'JSON'})
    try:
        data = request_json(f'{TWELVE_DATA_URL}/time_series?{params}')
        if data.get('status') == 'error' or 'values' not in data:
            message = data.get('message') or data.get('code') or 'لم يرجع مزود البيانات شموعاً لهذا الرمز.'
            return jsonify(error=f'Twelve Data: {message}', provider='Twelve Data'), 502
        rows = list(reversed(data['values']))
        closes = []
        for row in rows:
            try:
                closes.append(float(row['close']))
            except (KeyError, TypeError, ValueError):
                continue
        if len(closes) < 30:
            return jsonify(error=f'البيانات التاريخية المتاحة قليلة ({len(closes)} إغلاقاً فقط).'), 502
        latest = rows[-1]
        return jsonify(
            symbol=symbol, market=market, interval=interval,
            closes=closes, latest_price=closes[-1], latest_time=latest.get('datetime'),
            source='Twelve Data', count=len(closes),
            note='وقت آخر شمعة كما أعاده مزود البيانات؛ قد تختلف سرعة التحديث حسب السوق والخطة.'
        )
    except HTTPError as exc:
        body = exc.read().decode('utf-8', 'replace')[:500]
        logging.exception('Twelve Data HTTP error')
        return jsonify(error=f'خطأ من مزود البيانات (HTTP {exc.code}): {body}'), 502
    except (URLError, TimeoutError) as exc:
        logging.exception('Twelve Data connection error')
        return jsonify(error='تعذر الاتصال بمزود البيانات. تحقق من اتصال الخادم.'), 502
    except Exception as exc:
        logging.exception('Market data error')
        return jsonify(error=f'تعذر معالجة بيانات السوق: {exc}'), 500


@app.get('/api/symbol-search')
def symbol_search():
    key = api_key()
    if not key:
        return jsonify(error='مفتاح Twelve Data غير مضبوط على الخادم.'), 503
    query = request.args.get('query', '').strip()
    market = request.args.get('market', 'Crypto')
    if len(query) < 1:
        return jsonify(error='اكتب اسم الأصل أو رمزه.'), 400
    params = urlencode({'symbol': query, 'apikey': key})
    try:
        data = request_json(f'{TWELVE_DATA_URL}/symbol_search?{params}')
        if data.get('status') == 'error':
            return jsonify(error=data.get('message', 'تعذر البحث عن الرمز.')), 502
        allowed = {
            'Crypto': ('Cryptocurrency', 'Digital Currency'),
            'Forex': ('Forex', 'Currency'),
            'Commodities': ('Commodity', 'Commodities'),
            'Stocks': ('Common Stock', 'ETF', 'Stock')
        }.get(market, ())
        results = []
        for item in data.get('data', []):
            kind = str(item.get(' instrument_type') or item.get('instrument_type') or item.get('type') or '')
            if allowed and kind and not any(x.lower() in kind.lower() for x in allowed):
                continue
            provider_symbol = item.get('symbol')
            exchange = item.get('exchange') or item.get('mic_code') or ''
            if not provider_symbol:
                continue
            tv_symbol = provider_symbol
            if market == 'Forex' and '/' in provider_symbol:
                tv_symbol = 'FX:' + provider_symbol.replace('/', '')
            elif market == 'Stocks' and exchange:
                tv_symbol = exchange.upper() + ':' + provider_symbol
            elif market == 'Crypto' and '/' in provider_symbol:
                tv_symbol = 'BINANCE:' + provider_symbol.replace('/', '')
            results.append({
                'name': item.get('instrument_name') or provider_symbol,
                'symbol': provider_symbol, 'provider_symbol': provider_symbol,
                'tv_symbol': tv_symbol
            })
            if len(results) >= 15:
                break
        return jsonify(results=results, source='Twelve Data')
    except Exception as exc:
        logging.exception('Symbol search error')
        return jsonify(error=f'تعذر البحث عن الأصل: {exc}'), 502


@app.post('/api/analyze-image')
def analyze_image():
    key = os.getenv('OPENAI_API_KEY')
    if not key:
        return jsonify(error='خدمة وصف الصور غير مفعلة على الخادم.'), 503
    f = request.files.get('image')
    if not f:
        return jsonify(error='لم يتم إرسال صورة.'), 400
    data = f.read()
    if not data:
        return jsonify(error='الصورة فارغة.'), 400
    mime = f.mimetype or 'image/jpeg'
    if mime not in ('image/jpeg', 'image/png', 'image/webp'):
        return jsonify(error='صيغة الصورة غير مدعومة.'), 415
    market = request.form.get('market', 'غير محدد')
    asset = request.form.get('asset', 'غير محدد')
    timeframe = request.form.get('timeframe', 'غير محدد')
    try:
        from openai import OpenAI
        b64 = base64.b64encode(data).decode('ascii')
        client = OpenAI(api_key=key)
        response = client.responses.create(
            model=os.getenv('OPENAI_VISION_MODEL', 'gpt-4.1-mini'),
            input=[{'role': 'user', 'content': [
                {'type': 'input_text', 'text': (
                    'اكتب وصفاً عربياً محايداً لما يظهر بصرياً فقط في صورة مخطط مالي. '
                    f'السوق: {market}، الأصل: {asset}، الإطار: {timeframe}. '
                    'صف نوع الرسم والشموع والمؤشرات التي يمكن قراءتها بوضوح، '
                    'ولا تستنتج اتجاه السعر القادم أو تعطي توصية أو أمر شراء أو بيع أو نسبة نجاح. '
                    'لا تخترع أي قيمة غير مقروءة، واذكر حدود وضوح الصورة.'
                )},
                {'type': 'input_image', 'image_url': f'data:{mime};base64,{b64}'}
            ]}]
        )
        return jsonify(analysis=response.output_text)
    except Exception as exc:
        logging.exception('Image description failed')
        return jsonify(error='تعذر وصف الصورة. تحقق من إعداد API وتوفر رصيد الخدمة.'), 502


if __name__ == '__main__':
    app.run(host='0.0.0.0', port=int(os.getenv('PORT', '8000')), debug=False)

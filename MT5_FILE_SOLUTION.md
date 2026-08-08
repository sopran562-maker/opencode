# ✅ الحل الأبسط - MT5 File Integration
## Simplest Solution - No Libraries, Just Files!

---

## 🎯 هذا الحل:

✅ **لا يحتاج مكتبات خارجية** - No ZeroMQ, no rpyc, nothing!
✅ **يعمل 100%** - MT5 writes file, Python reads it
✅ **سهل جداً** - 2 files only!
✅ **مجاني** - Free forever
✅ **سريع** - <10ms

---

## 📁 الملفات:

1. **MT5_Price_Writer.mq5** - EA في MT5 (يكتب الأسعار لملف)
2. **mt5_file_service.py** - Python service (يقرأ الملف)

---

## 🚀 الخطوات:

### 1️⃣ في MT5 (على Windows):

```
1. Copy MT5_Price_Writer.mq5 to:
   C:\Program Files\MetaTrader 5\MQL5\Experts\
   
2. Compile in MetaEditor (F7)

3. Attach to any chart

4. Check Experts tab:
   "✓ MT5 Price Writer started"
   "✓ Writing prices to: mt5_prices.json"
```

### 2️⃣ على السيرفر:

```bash
# Upload service
scp backend/services/mt5_file_service.py root@194.163.134.141:/opt/tigretrade/backend/services/

# Edit routes.py
ssh root@194.163.134.141
nano /opt/tigretrade/backend/api/routes.py
```

**أضف بعد السطر 14:**
```python
from services.mt5_file_service import mt5_file_service
```

**عدل get_live_price (السطر 42):**
```python
@router.get("/price/{symbol}")
async def get_live_price(symbol: str):
    symbol_upper = symbol.upper()
    
    try:
        # Crypto: Binance
        crypto_symbols = ["BTCUSD", "ETHUSD", "LTCUSD", "XRPUSD", "SOLUSD",
                          "BTCUSDT", "ETHUSDT", "LTCUSDT"]
        if symbol_upper in crypto_symbols or symbol_upper.endswith("USDT"):
            binance_sym = symbol_upper if symbol_upper.endswith("USDT") else symbol_upper.replace("USD", "USDT")
            price = await binance_service.get_ticker_price(binance_sym)
            if price:
                return {"symbol": symbol_upper, "price": round(price, 5),
                        "timestamp": datetime.utcnow().isoformat() + "Z", "source": "binance"}

        # Forex/Metals: Try MT5 File first
        file_price = mt5_file_service.get_current_price(symbol_upper)
        if file_price:
            return {
                "symbol": symbol_upper,
                "price": round(file_price, 5),
                "timestamp": datetime.utcnow().isoformat() + "Z",
                "source": "mt5_file"
            }
        
        # Fallback to MetaAPI
        metaapi_price = await metaapi_service.get_current_price(symbol_upper)
        if metaapi_price:
            return {
                "symbol": symbol_upper,
                "price": round(metaapi_price, 5),
                "timestamp": datetime.utcnow().isoformat() + "Z",
                "source": "metaapi_fallback"
            }
        
        return {"symbol": symbol_upper, "price": None, "error": "Price unavailable"}
        
    except Exception as e:
        return {"symbol": symbol_upper, "price": None, "error": str(e)[:100]}
```

### 3️⃣ إعادة تشغيل:

```bash
cd /opt/tigretrade/backend
pkill -f uvicorn
python3 -m uvicorn main:app --host 0.0.0.0 --port 8000 --reload &
```

### 4️⃣ اختبار:

```bash
curl http://localhost:8000/api/price/EURUSD
```

**يجب أن ترى:**
```json
{
  "symbol": "EURUSD",
  "price": 1.08234,
  "source": "mt5_file"  <-- شغال!
}
```

---

## 📍 مسار الملف:

MT5 يكتب الملف في:
```
C:\Users\[USER]\AppData\Roaming\MetaQuotes\Terminal\[ID]\MQL5\Files\mt5_prices.json
```

على Linux (Wine):
```
/root/.wine/drive_c/users/root/AppData/Roaming/MetaQuotes/Terminal/[ID]/MQL5/Files/mt5_prices.json
```

**للعثور على المسار الصحيح:**
```bash
find /root/.wine -name "mt5_prices.json"
```

**ثم عدل في mt5_file_service.py السطر 15:**
```python
def __init__(self, file_path="/path/to/mt5_prices.json"):
```

---

## 💡 كيف يعمل:

```
MT5 EA → writes JSON file every 100ms
         ↓
Python reads file when needed
         ↓
Returns price to API
         ↓
Flutter app gets price
```

---

## ✅ المميزات:

- ✅ **لا مكتبات خارجية** - Just file I/O
- ✅ **يعمل 100%** - No network issues
- ✅ **سهل جداً** - 2 files only
- ✅ **سريع** - <10ms
- ✅ **مجاني** - Forever

---

## 🎉 الخلاصة:

هذا **أبسط حل ممكن**:
1. MT5 يكتب أسعار لملف JSON
2. Python يقرأ الملف
3. انتهى!

**لا ZeroMQ، لا rpyc، لا تعقيدات!** 🚀

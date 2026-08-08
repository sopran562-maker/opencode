import urllib.request
import urllib.error
import json

url = "https://sopran562--kimi-inference-app-run-server.modal.run/v1/chat/completions"

headers = {
    "Content-Type": "application/json"
}

data = {
    "model": "moonshotai/Kimi-K3",
    "messages": [{"role": "user", "content": "مرحباً"}]
}

req = urllib.request.Request(url, data=json.dumps(data).encode('utf-8'), headers=headers, method='POST')

print("جارٍ الاتصال بالخادم...")

try:
    with urllib.request.urlopen(req, timeout=120) as response:
        result = json.loads(response.read().decode('utf-8'))
        print("=== تم الرد بنجاح ===")
        print(result['choices'][0]['message']['content'])
except urllib.error.HTTPError as e:
    print(f"خطأ HTTP من السيرفر ({e.code}): {e.reason}")
    print("التفاصيل:", e.read().decode('utf-8'))
except Exception as e:
    print("خطأ:", e)

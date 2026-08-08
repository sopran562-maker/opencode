from openai import OpenAI

client = OpenAI(
    base_url="https://sopran562--kimi-inference-app-run-model.modal.run/v1",
    api_key="not-needed"
)

print("=== بدء الدردشة مع Kimi (اكتب 'exit' للخروج) ===")
messages = []

while True:
    try:
        user_input = input("\nأنت: ")
        if user_input.lower() in ["exit", "خروج"]:
            print("إغلاق الدردشة...")
            break

        if not user_input.strip():
            continue

        messages.append({"role": "user", "content": user_input})

        response = client.chat.completions.create(
            model="moonshotai/Kimi-k1.5",
            messages=messages
        )

        reply = response.choices[0].message.content
        print(f"\nKimi: {reply}")
        messages.append({"role": "assistant", "content": reply})

    except KeyboardInterrupt:
        print("\nإغلاق الدردشة...")
        break

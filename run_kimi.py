import modal

# تعريف مساحة تخزين لحفظ أوزان النموذج حتى لا يتم تحميلها كل مرة
volume = modal.Volume.from_name("huggingface-cache", create_if_missing=True)

image = (
    modal.Image.debian_slim(python_version="3.10")
    .pip_install("vllm==0.5.4", "torch", "transformers", "accelerate", "huggingface_hub")
)

app = modal.App("kimi-inference-app")

@app.function(
    image=image, 
    gpu="A100", 
    timeout=3600,
    volumes={"/root/.cache/huggingface": volume}
)
@modal.web_server(8000, startup_timeout=600)
def run_server():
    import os
    os.system("python3 -m vllm.entrypoints.openai.api_server --model moonshotai/Kimi-K3 --port 8000 --max-model-len 4096")

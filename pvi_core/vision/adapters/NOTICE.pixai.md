# PixAI architecture provenance

Vendored tensor architecture from https://huggingface.co/pixai-labs/pixai-tagger-v1.0/blob/9fe10addf9326e292da8a85a98ea74cd91b41771/tagger_pipeline.py

Upstream complete file SHA256: `3431279fdfff234f62664999fc1fe6bb20f1e8756f7435d0e165ebd4456f7fcd`.
The repository model card declares Apache-2.0. Original source attributes the backbone to SAM3/Detectron2 and rotary embedding implementations to Meta CodeLlama, RoPE-ViT and rotary-embedding-torch. Those provenance references are retained here:
- https://github.com/facebookresearch/sam3/blob/main/sam3/model/vitdet.py
- https://github.com/meta-llama/codellama/blob/main/llama/model.py
- https://github.com/naver-ai/rope-vit
- https://github.com/lucidrains/rotary-embedding-torch

Changes: retain LayerScale through ViTDetCls only; explicit imports; remove upstream pipeline/image processor and global registration. Model computation and state_dict names are unchanged. Runtime invokes local constructors and safetensors, never from_pretrained, AutoModel, exec, pickle or downloaded Python. Preprocessing lives in a separately tested local adapter. Source redistribution attribution does not validate model prediction quality.

# RunPod Serverless — ComfyUI 무검열 이미지 생성 워커
# (팟 kerotr5xru5eki의 구성을 서버리스 이미지로 이전)
# 모델은 부팅 시 startup.sh에서 다운로드 (이미지 용량 최소화, 콜드스타트 시 받음)

FROM runpod/pytorch:1.1.0-cu1281-torch280-ubuntu2404

# 기본 유틸
RUN apt-get update -y && apt-get install -y git curl wget unzip ffmpeg \
    && rm -rf /var/lib/apt/lists/*

# Python deps (cryptography 데비안 설치본 충돌 방지 — --ignore-installed)
# runpod==2.5.0 이상 고정: 2.5.0부터 빈 input 허용(Job has missing field(s) 오류 완화)
RUN pip install --no-cache-dir --ignore-installed 'runpod>=2.5.0' fastapi uvicorn

# ComfyUI
WORKDIR /
RUN git clone https://github.com/comfyanonymous/ComfyUI.git /ComfyUI

# ComfyUI 핵심 의존성 (requirements.txt) — 그래야 ComfyUI가 부팅됨
RUN pip install --no-cache-dir -r /ComfyUI/requirements.txt

# 커스텀 노드 (IPAdapter_plus — FaceID)
RUN git clone https://github.com/cubiq/ComfyUI_IPAdapter_plus.git /ComfyUI/custom_nodes/ComfyUI_IPAdapter_plus

# ReActor 노드 (얼굴 스왑) — 구 저장소(comfyui-reactor-node)는 GitHub 비활성화 → 신규 주소 사용
RUN git clone https://github.com/Gourieff/comfyui-reactor.git /ComfyUI/custom_nodes/comfyui-reactor-node

# ReActor 의존성 — requirements.txt 전체 + insightface/onnxruntime (빌드 실패 대비)
RUN pip install --no-cache-dir -r /ComfyUI/custom_nodes/comfyui-reactor-node/requirements.txt || true
RUN pip install --no-cache-dir insightface onnxruntime-gpu || true
# insightface가 실패할 경우 빌드 툴체인 재시도 (컴파일 필요할 수 있음)
RUN pip install --no-cache-dir --no-build-isolation insightface || true

# ★ ReActor NSFW 안전장치 비활성화 (무검열 파이프라인용)
#   ReActor가 생성 이미지를 NSFW로 판단해 제거 → 검은 이미지 반환 문제 해결
#   (2026-08-30 확정: "Checking for any unsafe content..." → 검은 5KB 출력)
#   주의: 파일명은 scripts/reactor_sfw.py (sfw.py 아님!)
RUN python3 - <<'EOF'
import pathlib
p = pathlib.Path("/ComfyUI/custom_nodes/comfyui-reactor-node/scripts")
targets = list(p.rglob("reactor_sfw.py"))
if not targets:
    print("WARN reactor_sfw.py not found")
else:
    for f in targets:
        src = f.read_text(encoding="utf-8", errors="replace")
        if "def nsfw_image_orig" not in src:
            src = src.replace("def nsfw_image(", "def nsfw_image_orig(")
            src += "\n\ndef nsfw_image(*args, **kwargs):\n    # 무검열 파이프라인: 항상 안전으로 판정 (NSFW 차단 비활성화)\n    return False\n"
            f.write_text(src, encoding="utf-8")
        print("patched:", f)
EOF

# 커스텀 노드 모델 디렉토리 생성 (startup이 모델 받는 곳)
RUN mkdir -p /models/checkpoints /models/controlnet /models/clip_vision \
    && mkdir -p /ComfyUI/models/checkpoints /ComfyUI/models/controlnet /ComfyUI/models/clip_vision \
    && mkdir -p /ComfyUI/models/insightface /ComfyUI/models/facerestore_models

# 핸들러 + 부팅 스크립트
COPY handler.py /handler.py
COPY startup.sh /startup.sh
RUN chmod +x /startup.sh

# ComfyUI 실행 포트
EXPOSE 3000

CMD ["bash", "/startup.sh"]
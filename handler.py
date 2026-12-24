
"""ComfyUI 서버리스 핸들러 — 무검열 이미지 생성/변환
RunPod Serverless Worker: input = {image_b64, prompt, mode, ...} → output = {image_b64, outputs}
"""
import json, base64, os, time, subprocess, urllib.request, uuid, glob

COMFY_URL = os.environ.get("COMFY_URL", "http://127.0.0.1:3000")

def upload(path):
    boundary = "----" + uuid.uuid4().hex
    with open(path, "rb") as f:
        data = f.read()
    body = b""
    body += f"--{boundary}\r\n".encode()
    body += b'Content-Disposition: form-data; name="image"; filename="in.png"\r\n'
    body += b"Content-Type: image/png\r\n\r\n" + data + b"\r\n"
    body += f"--{boundary}--\r\n".encode()
    req = urllib.request.Request(f"{COMFY_URL}/upload/image", data=body,
                                 headers={"Content-Type": f"multipart/form-data; boundary={boundary}"},
                                 method="POST")
    with urllib.request.urlopen(req, timeout=120) as r:
        return json.loads(r.read().decode()).get("name")

def submit(wf):
    req = urllib.request.Request(f"{COMFY_URL}/prompt", data=json.dumps({"prompt": wf}).encode(),
                                 headers={"Content-Type": "application/json"}, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=120) as r:
            return json.loads(r.read().decode()).get("prompt_id")
    except urllib.error.HTTPError as e:
        body = e.read().decode(errors="replace")
        print(f"[handler] ComfyUI prompt HTTP {e.code}: {body[:2000]}", flush=True)
        raise RuntimeError(f"ComfyUI {e.code}: {body[:2000]}")

def wait(pid, timeout=600):
    start = time.time()
    while time.time() - start < timeout:
        try:
            req = urllib.request.Request(f"{COMFY_URL}/history/{pid}")
            with urllib.request.urlopen(req, timeout=30) as r:
                hist = json.loads(r.read().decode())
            if pid in hist and hist[pid].get("outputs"):
                files = []
                for node, out in hist[pid]["outputs"].items():
                    for key in ("images", "videos", "gifs"):
                        for f in out.get(key, []):
                            files.append({"filename": f.get("filename", ""), "subfolder": f.get("subfolder", "")})
                return files
        except Exception:
            pass
        time.sleep(3)
    return []

def download(fname, subfolder=""):
    req = urllib.request.Request(f"{COMFY_URL}/view?filename={fname}&subfolder={subfolder}&type=output")
    with urllib.request.urlopen(req, timeout=120) as r:
        return r.read()

MODEL_REALVISXL = "RealVisXL_V5.0_fp16.safetensors"
MODEL_CREALISM = "crealism_v2.safetensors"
MODEL_ILLUSTRIOUS = "illustrious_xl.safetensors"
MODEL_JUGGERNAUT = "Juggernaut-XL_v9_RunDiffusionPhoto_v2.safetensors"

# ── Illustrious-XL (만화 NSFW) 모델 보증 — 크기+헤더 내용 검증, 손상 시 새로 받기 ──
# 배경: 부팅(startup.sh) 시 받은 파일이 "크기는 맞지만 내용 손상"이어서 ComfyUI 로드 실패
#        → 핸들러가 감지하나, 단일 소스(Liberata) 다운로드가 컨테이너에서 취약(188초 실패) 확인
# 해결: 멀티 소스 폴백(공식→미러) + 각 소스 retry 2 + 매 시도 전 tmp 삭제
ILLUST_PATH = "/ComfyUI/models/checkpoints/" + MODEL_ILLUSTRIOUS
ILLUST_TARGET = 6938040736
ILLUST_SOURCES = [
    ("huggingface(공식)", "https://huggingface.co/OnomaAIResearch/Illustrious-XL-v1.0/resolve/main/Illustrious-XL-v1.0.safetensors?download=true"),
    ("huggingface(미러)", "https://huggingface.co/Liberata/illustrious-xl-v1.0/resolve/main/Illustrious-XL-v1.0.safetensors?download=true"),
]

def _safetensors_header_ok(path, target_size):
    """크기 + safetensors 헤더(첫 8바이트 길이 + JSON)가 유효한지."""
    try:
        if os.path.getsize(path) != target_size:
            return False
        with open(path, "rb") as f:
            head = f.read(8)
            if len(head) != 8:
                return False
            n = int.from_bytes(head, "little")
            if not (1024 <= n <= 16 * 1024 * 1024):
                return False
            meta = f.read(n)
            json.loads(meta.decode("utf-8"))
        return True
    except Exception:
        return False

def _disk_report():
    import shutil
    lines = []
    for p in ["/ComfyUI/models/checkpoints", "/runpod-volume", "/tmp", "/"]:
        try:
            u = shutil.disk_usage(p)
            lines.append(f"{p} free={u.free//(1024**3)}GB total={u.total//(1024**3)}GB")
        except Exception as e:
            lines.append(f"{p} err={e}")
    return " | ".join(lines)

def ensure_illustrious():
    print(f"[handler] ensure_illustrious 진단: {_disk_report()}", flush=True)
    if _safetensors_header_ok(ILLUST_PATH, ILLUST_TARGET):
        return "ok"
    print("[handler] Illustrious-XL 손상/불완전 — 다운로드 시작", flush=True)
    # 원인(exit 23 = write error): 기존 손상 파일과 tmp 동시 존재로 디스크 부족. 다운로드 전 삭제해 공간 확보 후 tmp로 받기 -> 검증 -> rename
    #   → 다운로드 전 기존 손상 파일부터 삭제해 공간 확보 후 tmp로 받기 → 검증 → rename
    if os.path.exists(ILLUST_PATH):
        try:
            os.remove(ILLUST_PATH)
            print(f"[handler] 기존 손상 파일 삭제 완료 (공간 확보)", flush=True)
        except Exception as e:
            print(f"[handler] 기존 파일 삭제 실패: {e}", flush=True)
    tmp = ILLUST_PATH + ".tmp"
    tries = []
    for name, url in ILLUST_SOURCES:
        if os.path.exists(tmp):
            os.remove(tmp)
        for i in range(2):  # 소스당 최대 2회
            try:
                subprocess.run(["curl", "-fL", "--retry", "2", "--retry-all-errors", "-o", tmp, url],
                              check=True, timeout=1800)
            except subprocess.CalledProcessError as e:
                tries.append(f"{name}#{i+1}(exit {e.returncode})")
                # exit 23(쓰기 오류) = 디스크 부족 의심 → 남은 tmp 정리 후 재시도
                if e.returncode == 23:
                    import shutil as _sh
                    freed = []
                    for stale in glob.glob("/ComfyUI/models/checkpoints/*.tmp") + glob.glob("/runpod-volume/models/checkpoints/*.tmp"):
                        try:
                            sz = os.path.getsize(stale)
                            os.remove(stale)
                            freed.append(f"{os.path.basename(stale)}({sz//(1024**2)}MB)")
                        except Exception:
                            pass
                    try:
                        u = _sh.disk_usage("/ComfyUI/models/checkpoints")
                        print(f"[handler] exit23 정리: 삭제={freed or '없음'} checkpoints free={u.free//(1024**3)}GB", flush=True)
                    except Exception:
                        pass
                continue
            except subprocess.TimeoutExpired:
                tries.append(f"{name}#{i+1}(timeout)")
                continue
            if _safetensors_header_ok(tmp, ILLUST_TARGET):
                os.replace(tmp, ILLUST_PATH)
                print(f"[handler] ✅ Illustrious-XL 교체 완료 via {name} ({ILLUST_TARGET} bytes)", flush=True)
                return "replaced"
            tries.append(f"{name}#{i+1}(verify_fail)")
    print(f"[handler] Illustrious-XL 모든 소스 실패 — {tries} | {_disk_report()}", flush=True)
    return f"download_failed:{tries}"

def wf_single(prompt_info, input_name, seed, denoise, sim=None):
    sim = sim or {}
    ckpt = prompt_info.get("settings", {}).get("model", MODEL_REALVISXL)
    lora_pguy = float(sim.get("lora_pguy", 0.0))
    lora_segg = float(sim.get("lora_segg", 0.0))
    lora_char = float(sim.get("lora_char", 0.0))                          # 캐릭터 LoRA 강도 (0=끔)
    lora_char_name = sim.get("lora_char_name", "woman_1_001.safetensors") # 캐릭터 LoRA 파일
    wf = {
        "4": {"class_type": "CheckpointLoaderSimple", "inputs": {"ckpt_name": ckpt}},
        "5c": {"class_type": "LoadImage", "inputs": {"image": input_name}},
        "5d": {"class_type": "VAEEncode", "inputs": {"pixels": ["5c", 0], "vae": ["4", 2]}},
    }
    model_ref, clip_ref = ["4", 0], ["4", 1]
    # 성인 LoRA (pguy=남성/성기, segg=삽입 제스처) — 요청 시에만 체인 (anime: Illustrious-XL 호환)
    if lora_pguy > 0:
        wf["1l"] = {"class_type": "LoraLoader", "inputs": {"model": model_ref, "clip": clip_ref,
                     "lora_name": "pguy.safetensors", "strength_model": lora_pguy, "strength_clip": lora_pguy}}
        model_ref, clip_ref = ["1l", 0], ["1l", 1]
    if lora_segg > 0:
        wf["1l2"] = {"class_type": "LoraLoader", "inputs": {"model": model_ref, "clip": clip_ref,
                      "lora_name": "segg_gesture_v2.safetensors", "strength_model": lora_segg, "strength_clip": lora_segg}}
        model_ref, clip_ref = ["1l2", 0], ["1l2", 1]
    if lora_char > 0:
        wf["1l3"] = {"class_type": "LoraLoader", "inputs": {"model": model_ref, "clip": clip_ref,
                      "lora_name": lora_char_name, "strength_model": lora_char, "strength_clip": lora_char}}
        model_ref, clip_ref = ["1l3", 0], ["1l3", 1]
    wf["7"] = {"class_type": "CLIPTextEncode", "inputs": {"text": prompt_info["positive"], "clip": clip_ref}}
    wf["8"] = {"class_type": "CLIPTextEncode", "inputs": {"text": prompt_info["negative"], "clip": clip_ref}}
    wf["10"] = {"class_type": "KSampler", "inputs": {"seed": seed, "steps": prompt_info["settings"].get("steps", 28),
                "cfg": prompt_info["settings"].get("cfg", 6.0), "sampler_name": "dpmpp_2m", "scheduler": "normal",
                "denoise": denoise, "model": model_ref, "positive": ["7", 0], "negative": ["8", 0], "latent_image": ["5d", 0]}}
    wf["11"] = {"class_type": "VAEDecode", "inputs": {"samples": ["10", 0], "vae": ["4", 2]}}
    wf["12"] = {"class_type": "SaveImage", "inputs": {"filename_prefix": "out", "images": ["11", 0]}}
    return wf

def wf_3stage(prompt_info, input_name, seed, sim=None):
    pos, neg = prompt_info["positive"], prompt_info["negative"]
    steps = prompt_info["settings"].get("steps", 28)
    sim = sim or {}
    # 유사도 파라미터 — job 입력에서 조정 (재빌드 불필요)
    ip_w = float(sim.get("ipadapter_weight", 1.05))      # 얼굴 특징 강도 (0.5~1.5)
    ip_end = float(sim.get("ipadapter_end_at", 0.95))    # 적용 구간 (0~1)
    dn1 = float(sim.get("denoise1", 1.0))               # 1단계: 빈 캔버스에서 전체 생성 (1.0)
    dn2 = float(sim.get("denoise2", 0.80))               # 2단계 생성 강도
    rs_vis = float(sim.get("reactor_visibility", 1.0))   # 얼굴 스왑 강도 (0~1)
    rs_on = bool(sim.get("reactor_enabled", True))       # ReActor 자체 off (noface 계열: 완전 비활성화)
    # 성인 LoRA 강도 (0 = 끔, 기본 0.8)
    lora_pguy = float(sim.get("lora_pguy", 0.8))          # 남성/성기 표현
    lora_segg = float(sim.get("lora_segg", 0.8))          # 삽입 제스처
    lora_char = float(sim.get("lora_char", 0.0))          # 캐릭터 LoRA 강도 (0=끔)
    lora_char_name = sim.get("lora_char_name", "woman_1_001.safetensors")
    # 전신 비율 (세로) — prompt settings 기본값 사용
    width = int(prompt_info.get("settings", {}).get("width", 832))
    height = int(prompt_info.get("settings", {}).get("height", 1216))
    ckpt = prompt_info.get("settings", {}).get("model", MODEL_REALVISXL)
    wf = {
        "1": {"class_type": "CheckpointLoaderSimple", "inputs": {"ckpt_name": ckpt}},
        "2": {"class_type": "CheckpointLoaderSimple", "inputs": {"ckpt_name": ckpt}},
        # ★ 성인 LoRA 적용 (pguy + segg) — 있으면 적용, 없으면 원본 그대로
        "1l": {"class_type": "LoraLoader", "inputs": {"model": ["1", 0], "clip": ["1", 1], "lora_name": "pguy.safetensors", "strength_model": lora_pguy, "strength_clip": lora_pguy}},
        "1l2": {"class_type": "LoraLoader", "inputs": {"model": ["1l", 0], "clip": ["1l", 1], "lora_name": "segg_gesture_v2.safetensors", "strength_model": lora_segg, "strength_clip": lora_segg}},
        "3": {"class_type": "IPAdapterUnifiedLoaderFaceID", "inputs": {"model": ["1l2", 0], "preset": "FACEID PLUS V2", "lora_strength": 1.0, "provider": "CUDA"}},
        "5": {"class_type": "LoadImage", "inputs": {"image": input_name}},
        "6": {"class_type": "CLIPVisionLoader", "inputs": {"clip_name": "CLIP-ViT-H-14-laion2B-s32B-b79K.safetensors"}},
        "7": {"class_type": "CLIPTextEncode", "inputs": {"text": pos, "clip": ["1l2", 1]}},
        "8": {"class_type": "CLIPTextEncode", "inputs": {"text": neg, "clip": ["1l2", 1]}},
        "9": {"class_type": "IPAdapterFaceID", "inputs": {"model": ["3", 0], "ipadapter": ["3", 1], "image": ["5", 0], "clip_vision": ["6", 0], "weight": ip_w, "weight_faceidv2": ip_w, "weight_type": "linear", "combine_embeds": "concat", "start_at": 0.0, "end_at": ip_end, "embeds_scaling": "V only"}},
        # ★ 1단계: 빈 캔버스(empty latent)에서 시작 → 전신 구도 새로 생성 (원본 상반신 구도 탈피)
        "5d": {"class_type": "EmptyLatentImage", "inputs": {"width": width, "height": height, "batch_size": 1}},
        "10a": {"class_type": "KSampler", "inputs": {"seed": seed, "steps": 30, "cfg": 6.0, "sampler_name": "dpmpp_2m", "scheduler": "normal", "denoise": dn1, "model": ["9", 0], "positive": ["7", 0], "negative": ["8", 0], "latent_image": ["5d", 0]}},
        "11a": {"class_type": "VAEDecode", "inputs": {"samples": ["10a", 0], "vae": ["1", 2]}},
        # ★ 2단계 성인 LoRA 체인 (2026-12-24): 2단계도 pguy/segg 적용 — no-LoRA 재생성이 삽입 표현을 지우던 문제 수정
        "2l": {"class_type": "LoraLoader", "inputs": {"model": ["2", 0], "clip": ["2", 1], "lora_name": "pguy.safetensors", "strength_model": lora_pguy, "strength_clip": lora_pguy}},
        "2l2": {"class_type": "LoraLoader", "inputs": {"model": ["2l", 0], "clip": ["2l", 1], "lora_name": "segg_gesture_v2.safetensors", "strength_model": lora_segg, "strength_clip": lora_segg}},
        "7b": {"class_type": "CLIPTextEncode", "inputs": {"text": pos, "clip": ["2l2", 1]}},
        "8b": {"class_type": "CLIPTextEncode", "inputs": {"text": neg, "clip": ["2l2", 1]}},
        "5e": {"class_type": "VAEEncode", "inputs": {"pixels": ["11a", 0], "vae": ["2", 2]}},
        "10b": {"class_type": "KSampler", "inputs": {"seed": seed + 1, "steps": steps, "cfg": 8.0, "sampler_name": "dpmpp_2m", "scheduler": "normal", "denoise": dn2, "model": ["2l2", 0], "positive": ["7b", 0], "negative": ["8b", 0], "latent_image": ["5e", 0]}},
        "11b": {"class_type": "VAEDecode", "inputs": {"samples": ["10b", 0], "vae": ["2", 2]}},
        # ★ ReActor FaceSwap — 노드 14(SaveImage)의 입력이 ["13",0] 그대로 faceid 경로를 이룬다
        "13": {"class_type": "ReActorFaceSwap", "inputs": {"enabled": True, "input_image": ["11b", 0], "source_image": ["5", 0], "swap_model": "inswapper_128.onnx", "facedetection": "retinaface_resnet50", "face_restore_model": "GFPGANv1.4.pth", "visibility": rs_vis, "console_log_level": 1, "input_faces_index": "0", "source_faces_index": "0", "detect_gender_input": "no", "detect_gender_source": "no", "codeformer_weight": 0.5, "face_restore_visibility": 1.0}},
        "14": {"class_type": "SaveImage", "inputs": {"filename_prefix": "out", "images": ["13", 0]}},
    }
    # ReActor 완전 off (noface 계열): ReActor 노드 제거 + 저장 노드를 2단계 결과로 재배선 (2026-12-22)
    if not rs_on:
        del wf["13"]
        wf["14"]["inputs"]["images"] = ["11b", 0]
    # ★ 캐릭터 LoRA (선택) — 0보다 크면 pguy/segg 체인 뒤에 삽입, 후속 노드 참조 재배선
    if lora_char > 0:
        wf["1l3"] = {"class_type": "LoraLoader", "inputs": {"model": ["1l2", 0], "clip": ["1l2", 1],
                     "lora_name": lora_char_name, "strength_model": lora_char, "strength_clip": lora_char}}
        wf["3"]["inputs"]["model"] = ["1l3", 0]
        wf["7"]["inputs"]["clip"] = ["1l3", 1]
        wf["8"]["inputs"]["clip"] = ["1l3", 1]
    return wf

def wf_inpaint(prompt_info, input_name, mask_name, seed):
    ckpt = prompt_info.get("settings", {}).get("model", MODEL_CREALISM)
    return {
        "4": {"class_type": "CheckpointLoaderSimple", "inputs": {"ckpt_name": ckpt}},
        "5c": {"class_type": "LoadImage", "inputs": {"image": input_name}},
        "5m": {"class_type": "LoadImage", "inputs": {"image": mask_name}},
        "5d": {"class_type": "VAEEncode", "inputs": {"pixels": ["5c", 0], "vae": ["4", 2]}},
        "5e": {"class_type": "SetLatentNoiseMask", "inputs": {"samples": ["5d", 0], "mask": ["5m", 0]}},
        "7": {"class_type": "CLIPTextEncode", "inputs": {"text": prompt_info["positive"], "clip": ["4", 1]}},
        "8": {"class_type": "CLIPTextEncode", "inputs": {"text": prompt_info["negative"], "clip": ["4", 1]}},
        "10": {"class_type": "KSampler", "inputs": {"seed": seed, "steps": prompt_info["settings"].get("steps", 28), "cfg": prompt_info["settings"].get("cfg", 6.0), "sampler_name": "dpmpp_2m", "scheduler": "normal", "denoise": 1.0, "model": ["4", 0], "positive": ["7", 0], "negative": ["8", 0], "latent_image": ["5e", 0]}},
        "11": {"class_type": "VAEDecode", "inputs": {"samples": ["10", 0], "vae": ["4", 2]}},
        "12": {"class_type": "SaveImage", "inputs": {"filename_prefix": "out", "images": ["11", 0]}},
    }

def wf_reface(input_name, source_name):
    """ReActor FaceSwap 단독 — 대상 이미지(input_name)의 얼굴을 레퍼런스(source_name)로 교체"""
    return {
        "5c": {"class_type": "LoadImage", "inputs": {"image": input_name}},
        "5s": {"class_type": "LoadImage", "inputs": {"image": source_name}},
        "13": {"class_type": "ReActorFaceSwap", "inputs": {
            "enabled": True,
            "input_image": ["5c", 0],
            "source_image": ["5s", 0],
            "swap_model": "inswapper_128.onnx",
            "facedetection": "retinaface_resnet50",
            "face_restore_model": "GFPGANv1.4.pth",
            "visibility": 1.0,
            "console_log_level": 1,
            "input_faces_index": "0",
            "source_faces_index": "0",
            "detect_gender_input": "no",
            "detect_gender_source": "no",
            "codeformer_weight": 0.5,
            "face_restore_visibility": 1.0,
        }},
        "14": {"class_type": "SaveImage", "inputs": {"filename_prefix": "out", "images": ["13", 0]}},
    }

def wf_upscale(input_name):
    """Real-ESRGAN x2 업스케일 — 얼굴/피부 디테일 보존 (2026-12-14 추가)"""
    return {
        "5c": {"class_type": "LoadImage", "inputs": {"image": input_name}},
        "up1": {"class_type": "UpscaleModelLoader", "inputs": {"model_name": "RealESRGAN_x2plus.pth"}},
        "up2": {"class_type": "ImageUpscaleWithModel", "inputs": {"upscale_model": ["up1", 0], "image": ["5c", 0]}},
        "14": {"class_type": "SaveImage", "inputs": {"filename_prefix": "out", "images": ["up2", 0]}},
    }

def wf_openpose(prompt_info, input_name, pose_name, seed):
    pos, neg = prompt_info["positive"], prompt_info["negative"]
    ckpt = prompt_info.get("settings", {}).get("model", MODEL_REALVISXL)
    return {
        "1": {"class_type": "CheckpointLoaderSimple", "inputs": {"ckpt_name": ckpt}},
        "3": {"class_type": "IPAdapterUnifiedLoaderFaceID", "inputs": {"model": ["1", 0], "preset": "FACEID PLUS V2", "lora_strength": 1.0, "provider": "CUDA"}},
        "5": {"class_type": "LoadImage", "inputs": {"image": input_name}},
        "6": {"class_type": "CLIPVisionLoader", "inputs": {"clip_name": "CLIP-ViT-H-14-laion2B-s32B-b79K.safetensors"}},
        "7": {"class_type": "CLIPTextEncode", "inputs": {"text": pos, "clip": ["1", 1]}},
        "8": {"class_type": "CLIPTextEncode", "inputs": {"text": neg, "clip": ["1", 1]}},
        "9": {"class_type": "IPAdapterFaceID", "inputs": {"model": ["3", 0], "ipadapter": ["3", 1], "image": ["5", 0], "clip_vision": ["6", 0], "weight": 0.85, "weight_faceidv2": 0.85, "weight_type": "linear", "combine_embeds": "concat", "start_at": 0.0, "end_at": 0.85, "embeds_scaling": "V only"}},
        "5p": {"class_type": "LoadImage", "inputs": {"image": pose_name}},
        "cn": {"class_type": "ControlNetLoader", "inputs": {"control_net_name": "control_v11p_sd15_openpose.pth"}},
        "cnp": {"class_type": "ControlNetApplyAdvanced", "inputs": {"positive": ["7", 0], "negative": ["8", 0], "control_net": ["cn", 0], "image": ["5p", 0], "strength": 0.9, "start_percent": 0.0, "end_percent": 1.0}},
        "5c": {"class_type": "LoadImage", "inputs": {"image": input_name}},
        "5d": {"class_type": "VAEEncode", "inputs": {"pixels": ["5c", 0], "vae": ["1", 2]}},
        "10": {"class_type": "KSampler", "inputs": {"seed": seed, "steps": 30, "cfg": 6.0, "sampler_name": "dpmpp_2m", "scheduler": "normal", "denoise": 0.75, "model": ["9", 0], "positive": ["cnp", 0], "negative": ["cnp", 1], "latent_image": ["5d", 0]}},
        "11": {"class_type": "VAEDecode", "inputs": {"samples": ["10", 0], "vae": ["1", 2]}},
        "12": {"class_type": "SaveImage", "inputs": {"filename_prefix": "out", "images": ["11", 0]}},
    }

def wf_ltx_video(prompt_info, input_name, seed, frame_count=25, fps=24, width=768, height=1280, strength=0.35):
    """LTX-Video 0.9.5 이미지→비디오 (i2v) 워크플로 — 시작 프레임 이미지 + 긴 디스크립션 프롬프트.
    ComfyUI 0.3.65+ 네이티브 노드 사용. (2026-12-21 PoC)
    """
    ckpt = "ltx-video-2b-v0.9.5.safetensors"
    te = "t5xxl_fp8_e4m3fn_scaled.safetensors"
    pos = prompt_info.get("positive", "")
    neg = prompt_info.get("negative", "low quality, worst quality, deformed, distorted, disfigured, motion smear, motion artifacts, fused fingers, bad anatomy, weird hand, ugly")
    wf = {
        "38": {"class_type": "CLIPLoader", "inputs": {"clip_name": te, "type": "ltxv", "device": "default"}},
        "7": {"class_type": "CLIPTextEncode", "inputs": {"text": neg, "clip": ["38", 0]}},
        "6": {"class_type": "CLIPTextEncode", "inputs": {"text": pos, "clip": ["38", 0]}},
        "44": {"class_type": "CheckpointLoaderSimple", "inputs": {"ckpt_name": ckpt}},
        "77": {"class_type": "LTXVImgToVideo", "inputs": {"positive": ["6", 0], "negative": ["7", 0], "vae": ["44", 2], "image": ["78", 0], "width": width, "height": height, "length": frame_count, "batch_size": 1, "strength": strength}},
        "69": {"class_type": "LTXVConditioning", "inputs": {"positive": ["77", 0], "negative": ["77", 1], "frame_rate": fps}},
        "71": {"class_type": "LTXVScheduler", "inputs": {"scheduler": "sgm_uniform", "steps": 30, "max_shift": 2.05, "base_shift": 0.95, "stretch": True, "terminal": 0.1, "height": height, "width": width, "latent": ["77", 2]}},
        "73": {"class_type": "KSamplerSelect", "inputs": {"sampler_name": "euler"}},
        "72": {"class_type": "SamplerCustom", "inputs": {"add_noise": True, "noise_seed": seed, "cfg": 1.0, "model": ["44", 0], "positive": ["69", 0], "negative": ["69", 1], "sampler": ["73", 0], "sigmas": ["71", 0], "latent_image": ["77", 2]}},
        "8": {"class_type": "VAEDecode", "inputs": {"samples": ["72", 0], "vae": ["44", 2]}},
        "80": {"class_type": "CreateVideo", "inputs": {"images": ["8", 0], "audio": None, "fps": fps}},
        "81": {"class_type": "SaveVideo", "inputs": {"video": ["80", 0], "filename_prefix": "ltx", "format": "auto", "pix_fmt": "auto"}},
        "78": {"class_type": "LoadImage", "inputs": {"image": input_name}},
    }
    return wf

def handler(job):
    inp = job.get("input", {})
    image_b64 = inp.get("image_b64", "")
    prompt_info = inp.get("prompt", {})
    mode = inp.get("mode", "img2img")
    if mode == "upscale":
        if not image_b64:
            return {"error": "image_b64 required"}
        tmp = "/tmp/in.png"
        with open(tmp, "wb") as f:
            f.write(base64.b64decode(image_b64))
        input_name = upload(tmp)
        wf = wf_upscale(input_name)
        pid = submit(wf)
        files = wait(pid)
        if not files:
            return {"error": "upscale no output", "prompt_id": pid}
        img_bytes = download(files[0]["filename"], files[0]["subfolder"])
        return {
            "image_b64": base64.b64encode(img_bytes).decode(),
            "image_bytes": len(img_bytes),
            "filename": files[0]["filename"],
            "mode": mode,
        }
    if not image_b64:
        return {"error": "image_b64 required"}
    # Illustrious-XL 요청이면 파일 무결성 보증 (손상 시 재다운로드)
    if isinstance(prompt_info, dict) and prompt_info.get("settings", {}).get("model") == MODEL_ILLUSTRIOUS:
        st = ensure_illustrious()
        if st not in ("ok", "replaced"):
            return {"error": f"illustrious model ensure failed: {st}"}
    tmp = "/tmp/in.png"
    with open(tmp, "wb") as f:
        f.write(base64.b64decode(image_b64))
    input_name = upload(tmp)
    seed = int(time.time()) % 100000

    if mode == "inpaint" and inp.get("mask_b64"):
        mtmp = "/tmp/mask.png"
        with open(mtmp, "wb") as f:
            f.write(base64.b64decode(inp["mask_b64"]))
        mask_name = upload(mtmp)
        wf = wf_inpaint(prompt_info, input_name, mask_name, seed)
    elif mode == "reface" and inp.get("face_source_b64"):
        stmp = "/tmp/ref.png"
        with open(stmp, "wb") as f:
            f.write(base64.b64decode(inp["face_source_b64"]))
        source_name = upload(stmp)
        wf = wf_reface(input_name, source_name)
    elif mode == "openpose" and inp.get("pose_b64"):
        ptmp = "/tmp/pose.png"
        with open(ptmp, "wb") as f:
            f.write(base64.b64decode(inp["pose_b64"]))
        pose_name = upload(ptmp)
        wf = wf_openpose(prompt_info, input_name, pose_name, seed)
    elif mode == "faceid":
        sim = inp.get("similarity", {})
        wf = wf_3stage(prompt_info, input_name, seed, sim)
    elif mode == "video":
        wf = wf_ltx_video(prompt_info, input_name, seed,
                          frame_count=inp.get("frame_count", 25),
                          fps=inp.get("fps", 24),
                          width=inp.get("width", 768),
                          height=inp.get("height", 1280),
                          strength=inp.get("strength", 0.35))
    else:
        denoise = inp.get("denoise", 0.88 if prompt_info.get("level", 4) >= 4 else 0.6)
        wf = wf_single(prompt_info, input_name, seed, denoise, inp.get("similarity", {}))

    pid = submit(wf)
    files = wait(pid)
    if not files:
        # ComfyUI 로그 마지막 부분에서 원인 캡처
        reason = ""
        try:
            with open("/tmp/comfy.log", "r", errors="replace") as cf:
                clines = cf.read().split("\n")
            reason = "\n".join([l for l in clines[-30:] if l.strip()])
        except Exception:
            pass
        return {"error": "no output", "prompt_id": pid, "comfy_tail": reason[-2000:]}
    img_bytes = download(files[0]["filename"], files[0]["subfolder"])
    return {
        "image_b64": base64.b64encode(img_bytes).decode(),
        "image_bytes": len(img_bytes),
        "filename": files[0]["filename"],
        "mode": mode,
    }

# ── RunPod Serverless 엔트리포인트 ─────────────────────────
import runpod

# ComfyUI가 뜰 때까지 대기 (startup.sh가 이미 대기하지만 보험)
import time as _t
def _wait_comfy(timeout=300):
    st = _t.time()
    while _t.time() - st < timeout:
        try:
            import urllib.request as _u
            with _u.urlopen(f"{COMFY_URL}/system_stats", timeout=5) as r:
                if r.status == 200:
                    print("[handler] ComfyUI ready", flush=True)
                    return
        except Exception:
            pass
        _t.sleep(5)

_wait_comfy()
runpod.serverless.start({"handler": handler})

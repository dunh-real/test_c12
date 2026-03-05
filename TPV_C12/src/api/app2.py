"""
TPV_C12 OCR Extraction API - Drop-in replacement for ai.ocr/fastapi
Same API contract: upload → process → result + WebSocket
New engine: LightOnOCR-2-1B (vLLM local) + Ollama Qwen2.5 + two-end scanning
"""

import os
import sys
import json
import logging
import hashlib
import asyncio
import time
from pathlib import Path
from datetime import datetime
from typing import Dict

from fastapi import FastAPI, File, UploadFile, HTTPException, WebSocket, WebSocketDisconnect, Request
from fastapi.middleware.cors import CORSMiddleware
from dotenv import load_dotenv

# Add services to path
sys.path.insert(0, str(Path(__file__).parent.parent / "services"))

from chatbot_ocr_service import OCRService2 as OCRService
# from ocr_service import OCRService
from llm_service import LLMService
from pdf2img_service import PDF2IMG
from PIL import Image
import fitz

# Load .env từ đúng thư mục TPV_C12 (không phụ thuộc cwd)
load_dotenv(Path(__file__).parent.parent.parent / ".env")

# Directories
Path("uploads").mkdir(exist_ok=True)
Path("logs").mkdir(exist_ok=True)
Path("ocr_results").mkdir(exist_ok=True)
Path("temp_images").mkdir(exist_ok=True)

# Logging
logging.basicConfig(
    level=os.getenv("LOG_LEVEL", "INFO"),
    format="%(asctime)s [%(process)d] [%(levelname)s] %(message)s",
    handlers=[logging.FileHandler("logs/app.log"), logging.StreamHandler()]
)
logger = logging.getLogger(__name__)

# FastAPI
app = FastAPI(title="OCR Extraction API - TPV_C12 Engine")

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"], allow_credentials=True,
    allow_methods=["*"], allow_headers=["*"],
)

ALLOWED_EXTENSIONS = {"pdf", "png", "jpg", "jpeg"}

# --- State ---
cancelled_tasks: set = set()
processing_tasks: Dict[str, asyncio.Task] = {}
websocket_clients: Dict[str, WebSocket] = {}
document_formats: Dict[str, dict] = {}  # document_id → expected_format from client
MAX_CONCURRENT = int(os.getenv("MAX_CONCURRENT_REQUESTS", "1"))  # Mặc định 1: xử lý tuần tự để tránh GPU contention
ocr_semaphore = asyncio.Semaphore(MAX_CONCURRENT)
active_requests = 0
queued_requests = 0  # Số request đang chờ trong hàng đợi

# --- Models (loaded once at startup) ---
logger.info(f"MAX_CONCURRENT_REQUESTS={MAX_CONCURRENT}")
logger.info("Loading OCR + LLM models...")
ocr_service = OCRService()
llm_service = LLMService()
logger.info("Models loaded.")

# --- documenttype → internal doc_type mapping (same as ai.ocr) ---
DOCTYPE_MAP = {
    "investmentpolicy": "CHU_TRUONG",
    "projectinfo": "THONG_TIN_DU_AN",
    "contractorselectionplan": "KE_HOACH_LCNT",
    "biddingpackage": "QUAN_LY_GOI_THAU",
    "contract": "HOP_DONG",
    "paymenttransaction": "THANH_TOAN_TAM_UNG",
}


# ============================================================
# Helpers (same interface as ai.ocr)
# ============================================================

def allowed_file(filename: str) -> bool:
    return "." in filename and filename.rsplit(".", 1)[1].lower() in ALLOWED_EXTENSIONS


def generate_document_id(filename: str, file_size: int) -> str:
    ts = str(time.time())
    return hashlib.md5((filename + str(file_size) + ts).encode()).hexdigest()[:12]


def save_ocr_result(document_id: str, filename: str, text: str, metadata: dict):
    path = Path("ocr_results") / f"{document_id}.json"
    data = {
        "document_id": document_id,
        "original_filename": filename,
        "timestamp": datetime.now().isoformat(),
        "text": text,
        "char_count": len(text),
        "metadata": metadata,
    }
    with open(path, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)


def save_extraction_result(document_id: str, extraction_type: str, result: dict):
    path = Path("ocr_results") / f"{document_id}_extraction.json"
    data = {
        "document_id": document_id,
        "extraction_type": extraction_type,
        "timestamp": datetime.now().isoformat(),
        "result": result,
    }
    with open(path, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)


async def notify_ws(document_id: str, data: dict):
    ws = websocket_clients.get(document_id)
    if ws:
        try:
            await ws.send_json(data)
        except Exception:
            websocket_clients.pop(document_id, None)


def has_none(data):
    """Check if any value (except doc_type) is still None."""
    if data is None:
        return True
    if isinstance(data, dict):
        return any(has_none(v) for k, v in data.items() if k != "doc_type")
    if isinstance(data, list):
        return any(has_none(i) for i in data)
    return False


# ============================================================
# Core processing: two-end scanning (from main.py logic)
# ============================================================

def process_pdf_extract(filepath: str, doc_type: str, document_id: str, expected_format: dict = None) -> dict:
    """
    OCR all pages first, then combine text and extract once with LLM.
    """
    first_page_idx = 0
    last_page_idx = -1
    start_time = time.time()
    image_dir = Path("temp_images") / document_id
    image_dir.mkdir(parents=True, exist_ok=True)

    document = fitz.open(filepath)
    total_pages = document.page_count
    first_page = document.load_page(first_page_idx)
    last_page = document.load_page(last_page_idx)
    document.close()

    all_ocr_text = []

    # Phase 1: OCR all pages in batches
    BATCH_SIZE = 2  # tăng lên 3-4 nếu VRAM đủ

    # Render tất cả ảnh trước
    all_images = []
    for page_idx in range(total_pages):
        if document_id in cancelled_tasks:
            raise InterruptedError(f"Cancelled: {document_id}")

        PDF2IMG(filepath, str(image_dir), page_idx, page_idx)
        img_file = image_dir / f"{page_idx}.png"
        all_images.append(Image.open(img_file).convert("RGB"))

    # OCR theo batch
    for batch_start in range(0, total_pages, BATCH_SIZE):
        batch_end = min(batch_start + BATCH_SIZE, total_pages)
        batch_imgs = all_images[batch_start:batch_end]

        texts = ocr_service.ocr_images_batch(batch_imgs)

        for i, text in enumerate(texts):
            page_num = batch_start + i + 1
            all_ocr_text.append(f"[Trang {page_num}]\n{text}")

        # free memory
        for img in batch_imgs:
            img.close()

    # Phase 2: Combine all OCR text and extract once
    combined_text = "\n\n".join(all_ocr_text)

    # Dynamic format nếu client gửi, ngược lại dùng flow cũ
    if expected_format:
        json_template = llm_service.extract_dynamic(expected_format, combined_text, None)
    else:
        json_template = llm_service.extract_document_info(doc_type, combined_text, None)

    # Cleanup temp images
    try:
        import shutil
        shutil.rmtree(image_dir, ignore_errors=True)
    except Exception:
        pass

    processing_time = round(time.time() - start_time, 2)

    return {
        "success": True,
        "document_id": document_id,
        "type": [k for k, v in DOCTYPE_MAP.items() if v == doc_type][0],
        "data": json_template,
        "ocr_text": all_ocr_text,
        "processing_time": processing_time,
    }



def process_image_extract(filepath: str, doc_type: str, document_id: str, expected_format: dict = None) -> dict:
    """Single image OCR + extract."""
    start_time = time.time()

    img = Image.open(filepath).convert("RGB")
    text = ocr_service.ocr_image(img)

    if expected_format:
        json_template = llm_service.extract_dynamic(expected_format, text, None)
    else:
        json_template = llm_service.extract_document_info(doc_type, text, None)

    return {
        "success": True,
        "document_id": document_id,
        "type": [k for k, v in DOCTYPE_MAP.items() if v == doc_type][0],
        "data": json_template,
        "ocr_text": [text],
        "processing_time": round(time.time() - start_time, 2),
    }


# ============================================================
# Background task (mirrors ai.ocr _process_ocr_task)
# ============================================================

async def _process_task(document_id: str, documenttype: str):
    global active_requests, queued_requests

    # Notify client đang xếp hàng nếu có task khác đang chạy
    if active_requests >= MAX_CONCURRENT:
        queued_requests += 1
        logger.info(f"⏳ Queued: {document_id} | waiting={queued_requests} | active={active_requests}/{MAX_CONCURRENT}")
        await notify_ws(document_id, {"status": "queued", "position": queued_requests, "message": f"Đang chờ xử lý ({queued_requests} trong hàng đợi)"})

    async with ocr_semaphore:
        if queued_requests > 0:
            queued_requests -= 1
        active_requests += 1
        try:
            upload_dir = Path("uploads")
            matching = list(upload_dir.glob(f"{document_id}_*"))
            if not matching:
                await notify_ws(document_id, {"status": "error", "message": "File not found"})
                return

            filepath = matching[0]
            filename = filepath.name.split("_", 1)[1] if "_" in filepath.name else filepath.name
            doc_type = DOCTYPE_MAP.get(documenttype)

            if not doc_type:
                await notify_ws(document_id, {"status": "error", "message": f"Unknown documenttype: {documenttype}"})
                return

            logger.info(f"⚙️ Processing {document_id} | type={documenttype} | active={active_requests}/{MAX_CONCURRENT}")

            await notify_ws(document_id, {"status": "ocr_started"})

            loop = asyncio.get_event_loop()

            # Lấy expected_format nếu client đã gửi qua /api/format
            expected_format = document_formats.get(document_id)

            # Dispatch based on file type
            suffix = filepath.suffix.lower()
            if suffix == ".pdf":
                result = await loop.run_in_executor(
                    None, process_pdf_extract, str(filepath), doc_type, document_id, expected_format
                )
            elif suffix in (".png", ".jpg", ".jpeg"):
                result = await loop.run_in_executor(
                    None, process_image_extract, str(filepath), doc_type, document_id, expected_format
                )
            else:
                await notify_ws(document_id, {"status": "error", "message": f"Unsupported file: {suffix}"})
                return

            await notify_ws(document_id, {"status": "ocr_completed"})

            # Save results
            ocr_text = "\n\n---PAGE BREAK---\n\n".join(result.get("ocr_text", []))
            save_ocr_result(document_id, filename, ocr_text, {
                "upload_path": str(filepath),
                "processing_time": result.get("processing_time", 0),
                "file_size": filepath.stat().st_size,
            })
            save_extraction_result(document_id, documenttype, result.get("data", {}))

            await notify_ws(document_id, {
                "status": "completed",
                "document_id": document_id,
                "result": result,
                "message": "Processing completed",
            })

            # Close WebSocket
            ws = websocket_clients.get(document_id)
            if ws:
                try:
                    await ws.close()
                except Exception:
                    pass
                finally:
                    websocket_clients.pop(document_id, None)

        except InterruptedError:
            logger.info(f"🚫 Cancelled: {document_id}")
            await notify_ws(document_id, {"status": "cancelled"})
        except asyncio.CancelledError:
            logger.info(f"🚫 Task cancelled: {document_id}")
            await notify_ws(document_id, {"status": "cancelled"})
        except Exception as e:
            logger.exception(f"❌ Error processing {document_id}")
            await notify_ws(document_id, {"status": "error", "message": str(e)})
        finally:
            active_requests -= 1
            processing_tasks.pop(document_id, None)
            cancelled_tasks.discard(document_id)
            document_formats.pop(document_id, None)  # cleanup format sau khi xong


# ============================================================
# API Endpoints (identical contract to ai.ocr/fastapi)
# ============================================================

@app.get("/api/health")
async def health():
    return {
        "status": "healthy",
        "version": "2.0.0",
        "service": "OCR Extraction API - TPV_C12 Engine",
        "ocr_engine": "LightOnOCR-2-1B (vLLM local)",
        "llm_engine": "Ollama Qwen2.5",
        "max_concurrent_requests": MAX_CONCURRENT,
        "active_requests": active_requests,
        "queued_requests": queued_requests,
        "processing_documents": list(processing_tasks.keys()),
        "pending_formats": list(document_formats.keys()),
        "ocr_queue_size": len(ocr_service._queue) if hasattr(ocr_service, '_queue') else "N/A",
    }


@app.websocket("/ws/{document_id}")
async def websocket_endpoint(websocket: WebSocket, document_id: str):
    await websocket.accept()
    websocket_clients[document_id] = websocket
    logger.info(f"🔌 WS connected: {document_id}")

    try:
        while True:
            await websocket.receive_text()
    except WebSocketDisconnect:
        logger.warning(f"🔌 WS disconnected: {document_id}")
        cancelled_tasks.add(document_id)
        if document_id in processing_tasks:
            processing_tasks[document_id].cancel()
        websocket_clients.pop(document_id, None)


@app.post("/api/upload")
async def upload_file(file: UploadFile = File(...)):
    if not file.filename or not allowed_file(file.filename):
        raise HTTPException(status_code=400, detail="Only PDF/PNG/JPG/JPEG allowed")

    content = await file.read()
    file_size = len(content)
    document_id = generate_document_id(file.filename, file_size)

    filepath = Path("uploads") / f"{document_id}_{file.filename}"
    with open(filepath, "wb") as f:
        f.write(content)

    logger.info(f"📤 Upload: {file.filename} → {document_id}")

    return {
        "success": True,
        "document_id": document_id,
        "file_name": file.filename,
        "file_size": file_size,
    }

@app.post("/api/format/{document_id}")
async def receive_format(document_id: str, request: Request):
    """
    Nhận expected_format từ client và lưu theo document_id.
    Hỗ trợ 2 dạng body:
      1. {"expected_format": {"so_quyet_dinh": "", ...}}  (wrapped)
      2. {"so_quyet_dinh": "", ...}                        (flat)
    """
    body = await request.json()

    # Unwrap nếu client gửi dạng {"expected_format": {...}}
    if "expected_format" in body and isinstance(body["expected_format"], dict):
        expected_format = body["expected_format"]
    else:
        expected_format = body

    # Validate: phải là dict, không rỗng
    if not expected_format or not isinstance(expected_format, dict):
        raise HTTPException(status_code=400, detail="expected_format phải là JSON object không rỗng")

    # Kiểm tra file đã upload chưa
    matching = list(Path("uploads").glob(f"{document_id}_*"))
    if not matching:
        raise HTTPException(status_code=404, detail=f"Document {document_id} chưa được upload")

    document_formats[document_id] = expected_format
    logger.info(f"📋 Format received for {document_id} | fields={list(expected_format.keys())}")

    return {
        "success": True,
        "document_id": document_id,
        "fields_count": len(expected_format),
        "fields": list(expected_format.keys()),
        "message": "Format saved successfully",
    }

@app.post("/api/process/{document_id}")
async def process_document(document_id: str, documenttype: str):
    if documenttype not in DOCTYPE_MAP:
        raise HTTPException(status_code=400, detail=f"Invalid documenttype. Valid: {list(DOCTYPE_MAP.keys())}")

    matching = list(Path("uploads").glob(f"{document_id}_*"))
    if not matching:
        raise HTTPException(status_code=404, detail="File not found")

    task = asyncio.create_task(_process_task(document_id, documettype))
    processing_tasks[document_id] = task

    is_queued = active_requests >= MAX_CONCURRENT
    return {
        "success": True,
        "document_id": document_id,
        "message": "Queued, waiting for available slot" if is_queued else "Processing started",
        "status": "queued" if is_queued else "processing",
        "active_requests": active_requests,
        "queued_requests": queued_requests,
    }


@app.get("/api/result/{document_id}")
def get_result(document_id: str):
    json_path = Path("ocr_results") / f"{document_id}_extraction.json"
    if not json_path.exists():
        raise HTTPException(status_code=404, detail="Extraction result not found")

    with open(json_path, "r", encoding="utf-8") as f:
        data = json.load(f)

    return {"success": True, **data}


# ============================================================
# Run
# ============================================================

if __name__ == "__main__":
    import uvicorn
    uvicorn.run(app, host="0.0.0.0", port=5002)
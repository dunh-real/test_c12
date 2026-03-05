from pathlib import Path
import base64
import threading
import time
from io import BytesIO
from concurrent.futures import Future
from typing import Optional
import pypdfium2 as pdfium
from vllm import LLM, SamplingParams

MODEL_NAME = "lightonai/LightOnOCR-2-1B"
INPUT_DIR = "pdf_input"
OUTPUT_DIR = "ocr_output"


class OCRService2:
    """
    OCR service với queue-based batching.
    Nhiều request (nhiều file) gửi ảnh vào queue chung,
    background thread gom batch và gọi vLLM 1 lần → throughput cao hơn.
    """

    def __init__(self, model_name=MODEL_NAME, max_batch_size=8, batch_timeout=0.3):
        """
        Args:
            model_name: tên model OCR
            max_batch_size: số ảnh tối đa gom lại 1 batch (tuỳ VRAM)
            batch_timeout: thời gian chờ gom batch (giây) trước khi gửi inference
        """
        self.llm = LLM(
            model=model_name,
            trust_remote_code=True,
            dtype="bfloat16",
            limit_mm_per_prompt={"image": 1},
            mm_processor_cache_gb=0,
            enable_prefix_caching=False,
            gpu_memory_utilization=0.7,
            enforce_eager=True,
        )

        self.sampling_params = SamplingParams(
            temperature=0.2,
            top_p=0.9,
            max_tokens=4096,
        )

        # Queue-based batching
        self._max_batch_size = max_batch_size
        self._batch_timeout = batch_timeout
        self._queue_lock = threading.Lock()
        self._queue: list[tuple] = []  # [(pil_image, Future), ...]
        self._worker_thread = threading.Thread(target=self._batch_worker, daemon=True)
        self._worker_thread.start()

    # ----------------------------------------------------------
    # Internal: background worker gom batch và inference
    # ----------------------------------------------------------

    def _batch_worker(self):
        """Background thread: liên tục gom ảnh từ queue, chạy batch inference."""
        while True:
            batch = self._collect_batch()
            if not batch:
                time.sleep(0.05)
                continue

            images, futures = zip(*batch)
            try:
                results = self._run_batch_inference(list(images))
                for fut, text in zip(futures, results):
                    fut.set_result(text)
            except Exception as e:
                for fut in futures:
                    if not fut.done():
                        fut.set_exception(e)

    def _collect_batch(self) -> list[tuple]:
        """Gom tối đa max_batch_size items từ queue, chờ tối đa batch_timeout."""
        deadline = time.monotonic() + self._batch_timeout
        batch = []

        while len(batch) < self._max_batch_size:
            with self._queue_lock:
                remaining = self._max_batch_size - len(batch)
                taken = self._queue[:remaining]
                self._queue = self._queue[remaining:]
                batch.extend(taken)

            if len(batch) >= self._max_batch_size:
                break
            if batch and time.monotonic() >= deadline:
                break
            if not batch:
                # queue trống, chờ 1 chút rồi check lại
                time.sleep(0.02)
                if time.monotonic() >= deadline:
                    break
            else:
                time.sleep(0.02)

        return batch

    def _pil_to_data_url(self, pil_image):
        """Convert PIL image to base64 data URL for vllm chat."""
        buffer = BytesIO()
        pil_image.save(buffer, format="PNG")
        b64 = base64.b64encode(buffer.getvalue()).decode("utf-8")
        return f"data:image/png;base64,{b64}"

    def _run_batch_inference(self, pil_images: list) -> list[str]:
        """Gọi vLLM batch inference trực tiếp (không lock, chỉ worker thread gọi)."""
        conversations = [
            [
                {
                    "role": "user",
                    "content": [
                        {"type": "image_url", "image_url": {"url": self._pil_to_data_url(img)}},
                        {"type": "text", "text": "Extract all text from this document and convert to markdown format."},
                    ],
                }
            ]
            for img in pil_images
        ]

        outputs = self.llm.chat(
            messages=conversations,
            sampling_params=self.sampling_params,
            use_tqdm=False,
        )

        return [out.outputs[0].text.strip() for out in outputs]

    # ----------------------------------------------------------
    # Public API: submit ảnh vào queue, chờ kết quả
    # ----------------------------------------------------------

    def ocr_image(self, pil_image) -> str:
        """OCR 1 ảnh. Thread-safe, nhiều caller gọi đồng thời được."""
        fut = Future()
        with self._queue_lock:
            self._queue.append((pil_image, fut))
        return fut.result()  # block cho đến khi worker trả kết quả

    def ocr_images_batch(self, pil_images: list) -> list[str]:
        """
        OCR nhiều ảnh (từ 1 file PDF).
        Đẩy tất cả vào queue, worker sẽ gom chung với ảnh từ request khác.
        """
        if not pil_images:
            return []

        futures = []
        with self._queue_lock:
            for img in pil_images:
                fut = Future()
                self._queue.append((img, fut))
                futures.append(fut)

        return [fut.result() for fut in futures]

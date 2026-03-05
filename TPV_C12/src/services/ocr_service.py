import logging
import time
import re
import json
from PIL import Image
from vllm import LLM, SamplingParams
import torch

logger = logging.getLogger(__name__)

class OCRService:
    def __init__(self, model_path = 'lightonai/LightOnOCR-2-1B'):
        self.logger = logging.getLogger(self.__class__.__name__)
        
        # cau hinh VLLM toi uu cho GPU < 10GB
        # model 1B chi ton khoang 2-3GB
        self.llm = LLM(
            model = model_path,
            dtype = "bfloat16",
            trust_remote_code = True,
            limit_mm_per_prompt = {"image": 1},
            gpu_memory_utilization = 0.5,
            enforce_eager = True
        )
        
        self.sampling_params = SamplingParams(
            temperature = 0.2,
            top_p = 0.9,
            max_tokens = 4096,
            stop_token_ids = [151643, 151645],
            repetition_penalty = 1.35
        )
    
    def _resize_image(self, pil_image, max_dim = 1536):
        """Resize de tang toc do gap 3 lan ma van giu do net chu"""
        width, height = pil_image.size
        if max(width, height) <= max_dim:
            return pil_image
        
        scale = max_dim / max(width, height)
        new_w = int(width * scale)
        new_h = int(height * scale)
        return pil_image.resize((new_w, new_h), Image.Resampling.LANCZOS)
    
    def _remove_repetition(self, text, min_repeat_len=5, max_repeats=3):
        """Detect and remove repeated phrases in OCR output."""
        # Find repeated patterns: any phrase repeated more than max_repeats times
        pattern = re.compile(r'(.{' + str(min_repeat_len) + r',}?)\1{' + str(max_repeats) + r',}')
        cleaned = pattern.sub(r'\1', text)
        return cleaned

    def ocr_image(self, pil_image):
        """Core function: Image -. Markdown Text"""
        start_time = time.perf_counter()
        
        # 1.resize
        proccessed_img = self._resize_image(pil_image)
        
        # 2. prepare prompt
        prompt = "<|vision_start|><|image_pad|><|vision_end|>"
        
        inputs = {
            "prompt": prompt,
            "multi_modal_data": {"image": proccessed_img},
        }
        
        # 3. inference
        outputs = self.llm.generate([inputs], sampling_params = self.sampling_params)
        generated_text = outputs[0].outputs[0].text.strip()
        
        # 4.clean tags and remove repetitions
        generated_text = generated_text.replace("<|im_start|>", "").replace("<|im_end|>", "")
        generated_text = self._remove_repetition(generated_text)
        
        elapsed = time.perf_counter() - start_time
        self.logger.info(f"LightOnOCR Inference: {elapsed:.4f}s")
        
        return generated_text

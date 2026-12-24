"""Optional cross-encoder that rescores the best passages."""

import asyncio
import logging
from concurrent.futures import ThreadPoolExecutor

log = logging.getLogger(__name__)


class Reranker:
    def __init__(self, model: str, seconds: float):
        self.name, self.seconds = model, seconds
        self.thread = ThreadPoolExecutor(1)  # the model runs one batch at a time
        self.model = None
        self.hung = None

    def _load(self):
        import torch
        from sentence_transformers import CrossEncoder

        half = {"model_kwargs": {"torch_dtype": torch.float16}} if torch.cuda.is_available() else {}
        self.model = CrossEncoder(self.name, max_length=512, **half)
        self.model.predict([("warm", "up")] * 32)  # the first call compiles kernels

    async def load(self):
        await asyncio.get_running_loop().run_in_executor(self.thread, self._load)

    async def scores(self, query: str, passages: list[str]) -> list[float] | None:
        """A relevance from 0 to 1 per passage, or None if the model did not answer in time."""
        if self.hung and not self.hung.done():
            return None
        pairs = [(query, p) for p in passages]
        call = asyncio.get_running_loop().run_in_executor(
            self.thread, lambda: self.model.predict(pairs, batch_size=32).tolist()
        )
        try:
            return await asyncio.wait_for(asyncio.shield(call), self.seconds)
        except TimeoutError:
            log.error("reranker did not answer in %ss; keeping BM25 order", self.seconds)
            self.hung = call
            return None

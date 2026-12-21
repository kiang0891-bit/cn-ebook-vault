"""Bounded, in-process jobs for slow operations on the local library."""

import hashlib
import json
import logging
import secrets
import threading
import time
from collections import deque


class LibraryJobs:
    def __init__(self):
        self._condition = threading.Condition()
        self._jobs = {}
        self._active = {}
        self._queue = deque()
        self._worker = None
        self._closing = False

    def submit(self, name, operation, body):
        payload = dict(body)
        payload.pop("background", None)
        encoded = json.dumps(payload, sort_keys=True, ensure_ascii=True).encode()
        key = (name, hashlib.sha256(encoded).digest())
        with self._condition:
            if self._closing:
                raise ValueError("服务正在退出，请稍后重试")
            expiry = time.monotonic() - 30 * 60
            self._jobs = {
                token: job for token, job in self._jobs.items()
                if job.get("finished_at", float("inf")) > expiry
            }
            active = self._active.get(key)
            if active:
                return active
            # Keep in-flight work bounded and only retain a short history for polling.
            if len(self._active) >= 5:
                raise ValueError("后台任务已满，请等待当前任务完成")
            completed = sorted((job["finished_at"], token) for token, job in self._jobs.items()
                               if "finished_at" in job)
            for _, previous in completed[:-15]:
                del self._jobs[previous]
            token = secrets.token_hex(16)
            self._active[key] = token
            self._jobs[token] = {"status": "queued"}
            self._queue.append((token, key, operation, payload))
            if self._worker is None or not self._worker.is_alive():
                self._worker = threading.Thread(target=self._work, name="library-jobs", daemon=True)
                self._worker.start()
            self._condition.notify()
            return token

    def status(self, token):
        with self._condition:
            job = self._jobs.get(token)
            if job is None:
                return None
            return {key: value for key, value in job.items() if key != "finished_at"}

    def close(self):
        with self._condition:
            self._closing = True
            self._condition.notify()
            worker = self._worker
        if worker is not None:
            worker.join()

    def _work(self):
        while True:
            with self._condition:
                self._condition.wait_for(lambda: self._queue or self._closing)
                if not self._queue:
                    return
                token, key, operation, payload = self._queue.popleft()
                self._jobs[token] = {"status": "running"}
            logging.info("任务开始 %s", key[0])
            try:
                result = operation(payload)
                success = bool(result.get("ok", True))
                job = {"status": "succeeded" if success else "failed", "result": result}
                if not success:
                    job["message"] = result.get("message", "任务失败")
            except (OSError, ValueError) as error:
                job = {"status": "failed", "message": str(error)}
            except Exception:
                logging.exception("后台任务异常 %s", key[0])
                job = {"status": "failed", "message": "任务中断，请查看本地服务日志"}
            logging.info("任务结束 %s %s", key[0], job["status"])
            with self._condition:
                job["finished_at"] = time.monotonic()
                self._jobs[token] = job
                del self._active[key]

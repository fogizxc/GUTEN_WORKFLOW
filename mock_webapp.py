#!/usr/bin/env python3
"""
Local Mock Ebook Web App Receiver for testing the full pipeline BEFORE
your real storefront is built.

Accepts the exact same POST /api/v1/books/ingest multipart request that your
future production web app will implement, verifies Bearer auth, saves files
into mock_webapp_store/, and returns 201 Created with a remote_book_id.
"""

import json
import os
import uuid
from email.parser import BytesParser
from email.policy import default
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

from dotenv import load_dotenv

load_dotenv()

STORE_DIR = Path("mock_webapp_store")
API_KEY = os.getenv("WEBAPP_API_KEY", "dev-secret-key-change-me").strip()


class MockIngestHandler(BaseHTTPRequestHandler):
    def _send_json(self, code: int, payload: dict):
        body = json.dumps(payload, indent=2).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        if self.path == "/health":
            self._send_json(200, {"status": "ok", "service": "mock_ebook_webapp"})
            return
        self._send_json(404, {"error": "not_found"})

    def do_POST(self):
        if self.path != "/api/v1/books/ingest":
            self._send_json(404, {"error": "use POST /api/v1/books/ingest"})
            return

        auth = self.headers.get("Authorization", "")
        if API_KEY and auth != f"Bearer {API_KEY}":
            self._send_json(401, {"error": "unauthorized"})
            return

        content_type = self.headers.get("Content-Type", "")
        length = int(self.headers.get("Content-Length", "0"))
        body = self.rfile.read(length)

        raw_mime = f"Content-Type: {content_type}\r\nMIME-Version: 1.0\r\n\r\n".encode("utf-8") + body
        msg = BytesParser(policy=default).parsebytes(raw_mime)

        metadata = None
        files_received = {}

        for part in msg.iter_parts():
            field_name = part.get_param("name", header="content-disposition")
            filename = part.get_filename()
            payload = part.get_payload(decode=True) or b""
            if field_name == "metadata":
                metadata = json.loads(payload.decode("utf-8"))
            elif filename:
                files_received[field_name] = (filename, payload)

        if not metadata or "epub" not in files_received:
            self._send_json(400, {"error": "metadata JSON and epub file are required"})
            return

        remote_id = f"mock_{uuid.uuid4().hex[:10]}"
        slug = metadata.get("slug", remote_id)
        book_dir = STORE_DIR / metadata.get("niche", "general") / slug
        book_dir.mkdir(parents=True, exist_ok=True)

        (book_dir / "received_metadata.json").write_text(
            json.dumps(metadata, indent=2, ensure_ascii=False), encoding="utf-8"
        )
        for field_name, (fname, data) in files_received.items():
            (book_dir / fname).write_bytes(data)

        print(
            f"[MOCK WEBAPP] Saved '{metadata.get('title')}' "
            f"({metadata.get('pricing', {}).get('formatted_price')}) "
            f"files={list(files_received.keys())} -> {remote_id}"
        )

        self._send_json(201, {
            "status": "created",
            "remote_book_id": remote_id,
            "slug": slug,
            "received_files": list(files_received.keys()),
        })


def main():
    port = int(os.getenv("MOCK_PORT", "8000"))
    server = HTTPServer(("127.0.0.1", port), MockIngestHandler)
    print(f"Mock Web App listening on http://127.0.0.1:{port}/api/v1/books/ingest")
    server.serve_forever()


if __name__ == "__main__":
    main()

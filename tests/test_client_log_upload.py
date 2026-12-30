# -*- coding: utf-8 -*-
"""浏览器日志上传必须读完响应体，否则 keepalive 配额用完后日志全丢。"""
from __future__ import annotations

import shutil
import subprocess
import unittest
from tests.index_html_js import extract_index_decl, read_index_html


class ClientLogUploadTests(unittest.TestCase):
    @unittest.skipUnless(shutil.which("node"), "需要 node")
    def test_upload_consumes_response_body(self) -> None:
        source = extract_index_decl(read_index_html(), "postClientLogs")
        script = source + r"""
let lastClientLogFailureAt = 0, consumed = 0;
const errors = [];
console.error = (...args) => errors.push(args);
const fetch = async () => ({ ok: true, status: 200, arrayBuffer: async () => { consumed++; } });
postClientLogs([{ event: "a" }]);
postClientLogs([{ event: "b" }, { event: "c" }]);
setTimeout(() => process.stdout.write(`${consumed} ${errors.length}`), 20);
"""
        result = subprocess.run(
            ["node", "-"], input=script, capture_output=True, text=True, encoding="utf-8",
        )
        self.assertEqual(result.stdout, "2 0", result.stderr)


if __name__ == "__main__":
    unittest.main()

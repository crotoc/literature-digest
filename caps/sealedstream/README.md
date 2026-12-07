# caps/sealedstream

用口令加密/解密一整条字节流，可边读边写（迁移包、备份）。格式 `SMSEAL1`：scrypt 派生密钥 +
每 1 MiB 一块 AES-256-GCM，块序号进随机数、「最后一块」标志进认证数据，所以重排、截断、追加都会被发现；
口令错（`WrongPassphrase`）和数据坏（`SealedStreamCorrupt`）分开报。口令至少 12 个字符。
`SealWriter` 必须 `close()`（写最后一块）；`SealReader` 构造时就验口令。

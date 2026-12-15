/* 分段上传每段多大：导入文献和备份恢复共用。
 *
 * 两头都有墙：Cloudflare 免费版单次请求最大 100 MB；反向代理读一个请求最多等 60 秒。固定用小段，
 * 快网会把时间花在等服务器回话上；固定用大段，慢网一段传不完就被掐断、永远重来。
 * 所以按实测网速走：从 5 MB 起，让一段大约传 8 秒，最大 64 MB；失败就减半。 */
(function () {
  var MB = 1048576, MIN = MB, MAX = 64 * MB, SECONDS = 8;
  window.__chunkSizer = function () {
    var size = 5 * MB;
    return {
      size: function () { return size; },
      ok: function (bytes, ms) {
        if (bytes < size) { return; }                 // 文件的最后一小段，量不出网速
        var wanted = bytes / Math.max(ms, 1) * 1000 * SECONDS;
        size = Math.round(Math.max(MIN, Math.min(MAX, wanted, size * 4)));    // 一次最多放大 4 倍
      },
      failed: function () { size = Math.max(MIN, Math.round(size / 2)); }
    };
  };
})();

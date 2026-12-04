/* common.js —— 各页面共用的小工具（在 auth.js 之前引入）
 *
 * 这几样原先在 4~5 个页面里各抄了一份：照片地址、日期格式、WGS-84→GCJ-02、高德瓦片、提示条。
 * 抄多份的代价是改一处漏三处，所以收进这里。
 */

(function () {
  // 照片：库里存 key（形如 photos/20261122/xxx.jpg），页面自己拼这个同域地址。
  // 后端 /uploads/file 会校验登录和 photos/ 前缀，key 不再需要"换一次链接"。
  window.photoSrc = function (key) {
    return key ? '/api/v1/uploads/file?key=' + encodeURIComponent(key) : '';
  };

  // 本地时间 "2026-11-30T14:05"（给 datetime-local 输入框用）
  window.nowLocal = function () {
    var d = new Date();
    var p = function (n) { return String(n).padStart(2, '0'); };
    return d.getFullYear() + '-' + p(d.getMonth() + 1) + '-' + p(d.getDate()) +
      'T' + p(d.getHours()) + ':' + p(d.getMinutes());
  };

  // 年月日 "2026-11-30"：游迹只记到"哪一天"，不带时分
  window.mdOf = function (iso) {
    var d = new Date(iso);
    if (isNaN(d.getTime())) return '';
    var p = function (n) { return String(n).padStart(2, '0'); };
    return d.getFullYear() + '-' + p(d.getMonth() + 1) + '-' + p(d.getDate());
  };

  // 高德底图瓦片：坐标系就是 GCJ-02，和 spots / 游迹里的坐标同一套基准
  window.AMAP_TILE = 'https://webrd0{s}.is.autonavi.com/appmaptile?lang=zh_cn&size=1&scale=1&style=8&x={x}&y={y}&z={z}';

  // ── WGS-84 → GCJ-02 ──
  // 浏览器定位给的是 WGS-84，高德底图是 GCJ-02，不转会偏几百米，放大到街道就露馅
  var WGS_A = 6378245.0;
  var WGS_EE = 0.00669342162296594323;

  function outOfChina(lat, lng) {
    return lng < 72.004 || lng > 137.8347 || lat < 0.8293 || lat > 55.8271;
  }

  function tLat(x, y) {
    var r = -100.0 + 2.0 * x + 3.0 * y + 0.2 * y * y + 0.1 * x * y + 0.2 * Math.sqrt(Math.abs(x));
    r += (20.0 * Math.sin(6.0 * x * Math.PI) + 20.0 * Math.sin(2.0 * x * Math.PI)) * 2.0 / 3.0;
    r += (20.0 * Math.sin(y * Math.PI) + 40.0 * Math.sin(y / 3.0 * Math.PI)) * 2.0 / 3.0;
    r += (160.0 * Math.sin(y / 12.0 * Math.PI) + 320.0 * Math.sin(y * Math.PI / 30.0)) * 2.0 / 3.0;
    return r;
  }

  function tLng(x, y) {
    var r = 300.0 + x + 2.0 * y + 0.1 * x * x + 0.1 * x * y + 0.1 * Math.sqrt(Math.abs(x));
    r += (20.0 * Math.sin(6.0 * x * Math.PI) + 20.0 * Math.sin(2.0 * x * Math.PI)) * 2.0 / 3.0;
    r += (20.0 * Math.sin(x * Math.PI) + 40.0 * Math.sin(x / 3.0 * Math.PI)) * 2.0 / 3.0;
    r += (150.0 * Math.sin(x / 12.0 * Math.PI) + 300.0 * Math.sin(x / 30.0 * Math.PI)) * 2.0 / 3.0;
    return r;
  }

  window.wgs2gcj = function (lat, lng) {
    if (outOfChina(lat, lng)) return { lat: lat, lng: lng };
    var dLat = tLat(lng - 105.0, lat - 35.0);
    var dLng = tLng(lng - 105.0, lat - 35.0);
    var radLat = lat / 180.0 * Math.PI;
    var magic = Math.sin(radLat);
    magic = 1 - WGS_EE * magic * magic;
    var sqrtMagic = Math.sqrt(magic);
    dLat = (dLat * 180.0) / ((WGS_A * (1 - WGS_EE)) / (magic * sqrtMagic) * Math.PI);
    dLng = (dLng * 180.0) / (WGS_A / sqrtMagic * Math.cos(radLat) * Math.PI);
    return { lat: lat + dLat, lng: lng + dLng };
  };

  // 底部提示条：同一个元素复用，默认 2.6 秒自己收起来
  window.toast = function (msg, ms) {
    var el = document.getElementById('toast');
    if (!el) {
      el = document.createElement('div');
      el.id = 'toast';
      el.className = 'toast';
      document.body.appendChild(el);
    }
    el.textContent = msg;
    el.classList.add('show');
    if (el._timer) clearTimeout(el._timer);
    el._timer = setTimeout(function () { el.classList.remove('show'); }, ms || 2600);
  };
})();

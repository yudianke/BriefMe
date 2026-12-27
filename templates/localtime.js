// 把 data-utc 里的 UTC 时间转成用户当地时间显示。
// 数据库统一存 UTC；本地化只在前端发生。
//
// 相对时间的措辞跟随界面语言：两种写法一起写进 DOM（见 NA.setText），
// 切换语言时不用重算。悬停提示是 title 属性、放不下两份，才需要监听语言变化。
(function () {
  function rel(d, now, en) {
    var mins = Math.floor((now - d) / 60000);
    if (mins < 1) return en ? "just now" : "刚刚";
    if (mins < 60) return en ? (mins + (mins > 1 ? " mins ago" : " min ago")) : (mins + " 分钟前");
    var h = Math.floor(mins / 60);
    if (h < 24) return en ? (h + (h > 1 ? " hrs ago" : " hr ago")) : (h + " 小时前");
    var days = Math.floor(h / 24);
    return en ? (days + (days > 1 ? " days ago" : " day ago")) : (days + " 天前");
  }

  // 首次显示、恢复前台和每分钟检查。长列表只改真正变化的标签。
  var previous = new WeakMap();
  function refresh() {
    if (document.hidden) return;
    var now = Date.now();
    var lang = window.NA ? NA.lang() : "zh";
    var format = new Intl.DateTimeFormat(lang === "en" ? "en-US" : "zh-CN", {
      year: "numeric", month: "numeric", day: "numeric", hour: "2-digit", minute: "2-digit"
    });
    var zone = format.resolvedOptions().timeZone;
    document.querySelectorAll("time.ts[data-utc]").forEach(function (el) {
      var raw = el.getAttribute("data-utc");
      var old = previous.get(el) || {};
      var date = old.raw === raw ? old.date : new Date(raw);
      if (isNaN(date)) return;
      var zh = rel(date, now, false);
      if (old.zh !== zh) {
        if (window.NA) NA.setText(el, zh, rel(date, now, true));
        else el.textContent = zh;
      }
      if (old.raw !== raw || old.lang !== lang || old.zone !== zone) {
        el.setAttribute("datetime", date.toISOString());
        el.title = format.format(date);
      }
      previous.set(el, {raw: raw, date: date, lang: lang, zone: zone, zh: zh});
    });
  }
  window.BriefTime = {refresh: refresh};
  refresh();
  if (window.NA) NA.onChange(refresh);
  window.addEventListener("pageshow", refresh);
  document.addEventListener("visibilitychange", refresh);
  window.setInterval(refresh, 60000);
})();

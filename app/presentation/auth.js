/* auth.js —— 所有页面的"先登录再进"开关
 *
 * 用法：在页面主脚本的第一句 await 之前调用
 *     const who = await requireLogin();
 *     if (!who) return;          // 只关心"能不能进"时，判空就够了
 * 返回对象：已登录，值是当前用户（/users/me 的 body）—— 要画昵称/头像的页面直接拿它，不用再请求一次
 * 返回 true：连不上后端（或后端出错），按"已登录"继续跑，但手里没有用户信息
 * 返回 false：没登录，已经跳到登录页了（调用方直接 return，别再渲染空页面）
 *
 * 为什么放在公共文件而不是每页写一遍：六个页面都要这段，复制六份迟早改漏一份。
 * 为什么用 /users/me 当开关：这个端点会对未登录返回 401，一个请求就能判断，
 * 不用另造一个 /auth/status。
 */
window.requireLogin = async function () {
  try {
    const r = await fetch('/api/v1/users/me', { headers: { Accept: 'application/json' } });
    // 200：顺手把 body 交出去，调用方要"我是谁"就不用再请求第二次
    if (r.ok) return await r.json();
    // 其它状态（5xx 之类）：当"连上了但读不出人"，继续往下跑，别把人当未登录踢走
    if (r.status !== 401) return true;
  } catch (e) {
    // 连不上后端时不要把人当未登录踢走：页面自己会显示"没连上"的提示，
    // 踢走反而让人以为是账号问题
    return true;
  }
  // next 把当前页面（含 #hash）带上，登录完直接回原位，不用用户自己找回来
  const next = location.pathname + location.hash;
  location.replace('/ui/login.html?next=' + encodeURIComponent(next));
  return false;
};

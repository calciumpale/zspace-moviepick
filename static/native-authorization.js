const key = window.location.hash.slice(1);
window.history.replaceState(null, '', window.location.pathname);

const statusText = document.getElementById('setup-status');
const start = document.getElementById('setup-start');
const link = document.getElementById('setup-link');
const form = document.getElementById('setup-code');
const value = document.getElementById('setup-value');
const submit = form.querySelector('button');
let expiration;

async function perform(action, extra = {}) {
  const response = await fetch('/api/operator/native-authorization', {
    method: 'POST',
    headers: {'Content-Type': 'application/json', 'X-Direct-Pick-Setup': key},
    body: JSON.stringify({action, ...extra}),
  });
  const data = await response.json();
  if (!response.ok) throw new Error(data.error || '暂时无法连接极空间。');
  return data;
}

function completed() {
  clearTimeout(expiration);
  statusText.textContent = '已授权。回到「直达影视」即可提交磁力下载。';
  start.hidden = true;
  link.hidden = true;
  form.hidden = true;
}

start.addEventListener('click', async () => {
  start.disabled = true;
  statusText.textContent = '正在连接极空间…';
  try {
    const data = await perform('start');
    const route = new URL(data.url);
    if (route.origin !== 'https://oauth.zconnect.cn' || route.pathname !== '/wbui/authorize') {
      throw new Error('无法确认极空间官方授权地址。');
    }
    link.href = route.href;
    link.hidden = false;
    form.hidden = false;
    start.hidden = true;
    statusText.textContent = '官方链接约 3 分钟内有效。';
    clearTimeout(expiration);
    expiration = setTimeout(() => {
      statusText.textContent = '授权链接已过期，请重新生成。';
      value.value = '';
      link.hidden = true;
      form.hidden = true;
      start.hidden = false;
    }, (data.expires_in || 0) * 1000);
  } catch (error) {
    statusText.textContent = error.message;
  } finally {
    start.disabled = false;
  }
});

form.addEventListener('submit', async event => {
  event.preventDefault();
  if (submit.disabled) return;
  submit.disabled = true;
  statusText.textContent = '正在核对授权码…';
  try {
    const result = await perform('submit', {code: value.value.trim()});
    if (result.authorized) completed();
  } catch (error) {
    statusText.textContent = error.message;
    link.hidden = true;
    form.hidden = true;
    start.hidden = false;
  } finally {
    value.value = '';
    submit.disabled = false;
  }
});

if (/^[A-Za-z0-9_-]{40,100}$/.test(key)) {
  perform('status').then(data => {
    if (data.authorized) completed();
    else start.hidden = false;
  }).catch(error => { statusText.textContent = error.message; });
} else {
  statusText.textContent = '请用管理员收到的完整设置链接打开此页。';
}

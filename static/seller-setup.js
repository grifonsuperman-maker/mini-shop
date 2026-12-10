const field = document.querySelector('input[name="invite"]');
const token = window.location.hash.slice(1);
if (field && /^[a-zA-Z0-9_-]{43}$/.test(token)) {
  field.value = token;
  window.history.replaceState(null, "", window.location.pathname);
}

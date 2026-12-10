"""Read the fields of an application form with Playwright.

Every visible input, select and textarea is tagged with data-jh-id so it can
be filled later. Radio buttons and checkboxes that share a name become one
field with options.
"""

from __future__ import annotations

from dataclasses import dataclass, field

READ_JS = r"""
() => {
  const visible = el => {
    if (el.type === 'file') return true;           // file inputs are often hidden behind a button
    const r = el.getBoundingClientRect(), s = getComputedStyle(el);
    return (r.width > 0 || r.height > 0) && s.visibility !== 'hidden' && s.display !== 'none';
  };
  const clean = t => (t || '').replace(/\s+/g, ' ').replace(/\*\s*$/, '').trim();
  const labelOf = el => {
    if (el.id) {
      const l = document.querySelector(`label[for="${CSS.escape(el.id)}"]`);
      if (l && clean(l.innerText)) return clean(l.innerText);
    }
    const by = el.getAttribute('aria-labelledby');
    if (by) {
      const t = by.split(/\s+/).map(i => (document.getElementById(i) || {}).innerText || '').join(' ');
      if (clean(t)) return clean(t);
    }
    if (el.getAttribute('aria-label')) return clean(el.getAttribute('aria-label'));
    const wrap = el.closest('label');
    if (wrap && clean(wrap.innerText)) return clean(wrap.innerText);
    let p = el.parentElement;
    for (let i = 0; i < 5 && p; i++, p = p.parentElement) {
      const l = p.querySelector('label, legend, .label, .application-label, [class*="label"]');
      if (l && !l.contains(el) && clean(l.innerText)) return clean(l.innerText);
    }
    return clean(el.placeholder || el.name || el.id || '');
  };
  const groupLabel = el => {
    const fs = el.closest('fieldset');
    if (fs) { const lg = fs.querySelector('legend'); if (lg && clean(lg.innerText)) return clean(lg.innerText); }
    let p = el.parentElement;
    for (let i = 0; i < 6 && p; i++, p = p.parentElement) {
      if (p.querySelectorAll(`input[name="${CSS.escape(el.name)}"]`).length > 1 || i > 1) {
        const l = [...p.querySelectorAll('label, legend, .label, [class*="label"], [class*="question"]')]
          .find(x => !x.contains(el) && !x.querySelector('input') && clean(x.innerText));
        if (l) return clean(l.innerText);
      }
    }
    return clean(el.name);
  };
  const out = [];
  const groups = {};
  let n = 0;
  for (const el of document.querySelectorAll('input, select, textarea')) {
    const type = (el.tagName === 'SELECT' ? 'select' : el.tagName === 'TEXTAREA' ? 'textarea' : (el.type || 'text')).toLowerCase();
    if (['hidden', 'submit', 'button', 'image', 'reset', 'search', 'password'].includes(type)) continue;
    if (el.disabled || !visible(el)) continue;
    if (type === 'radio' || (type === 'checkbox' && el.name && document.querySelectorAll(`input[type=checkbox][name="${CSS.escape(el.name)}"]`).length > 1)) {
      const key = type + ':' + el.name;
      if (!groups[key]) {
        groups[key] = { jh: String(n++), type: type === 'radio' ? 'radio' : 'checkboxes', name: el.name,
                        label: groupLabel(el), required: el.required, options: [], value: '' };
        out.push(groups[key]);
      }
      el.setAttribute('data-jh-id', groups[key].jh);
      const opt = labelOf(el) || el.value;
      groups[key].options.push(opt);
      if (el.checked) groups[key].value = groups[key].value ? groups[key].value + '; ' + opt : opt;
      continue;
    }
    const jh = String(n++);
    el.setAttribute('data-jh-id', jh);
    const f = { jh, type, name: el.name || el.id || '', label: labelOf(el), required: el.required || el.getAttribute('aria-required') === 'true',
                options: [], value: type === 'checkbox' ? (el.checked ? 'yes' : '') : (el.value || '') };
    if (el.getAttribute('role') === 'combobox') f.type = 'combobox';
    if (type === 'select') f.value = el.value !== '' && el.selectedIndex >= 0 ? clean(el.options[el.selectedIndex].text) : '';
    if (type === 'select') f.options = [...el.options].filter(o => o.value !== '' || clean(o.text)).map(o => clean(o.text)).filter(t => t && !/^(select|choose|please select|--)/i.test(t));
    if (type === 'file') f.accept = el.accept || '';
    out.push(f);
  }
  return out;
}
"""

CAPTCHA_JS = r"""
() => !!document.querySelector(
  'iframe[src*="recaptcha"], iframe[src*="hcaptcha"], iframe[src*="challenges.cloudflare"], .g-recaptcha, .h-captcha, .cf-turnstile, [data-sitekey]'
)
"""


@dataclass
class Field:
    jh: str                 # data-jh-id on the page
    type: str               # text, email, tel, url, textarea, select, radio, checkboxes, checkbox, file, combobox, ...
    label: str
    name: str = ""
    required: bool = False
    options: list[str] = field(default_factory=list)
    value: str = ""
    accept: str = ""
    frame: int = 0          # index of the frame the field is in

    @property
    def selector(self) -> str:
        return f'[data-jh-id="{self.jh}"]'


def read_fields(page) -> list[Field]:
    """Fields from the page and any iframes (Greenhouse forms are often embedded)."""
    fields: list[Field] = []
    for i, frame in enumerate(page.frames):
        try:
            raw = frame.evaluate(READ_JS)
        except Exception:  # cross-origin or detached frames
            continue
        for r in raw:
            fields.append(Field(jh=r["jh"], type=r["type"], label=r["label"], name=r.get("name", ""),
                                required=bool(r.get("required")), options=r.get("options") or [],
                                value=r.get("value") or "", accept=r.get("accept") or "", frame=i))
    return fields


def has_captcha(page) -> bool:
    for frame in page.frames:
        try:
            if frame.evaluate(CAPTCHA_JS):
                return True
        except Exception:
            continue
    return False

const DEFAULT_KEYS = 'pass(word)?|secret|token|authori[sz]ation|api[_-]?key|cookie|session|otp|code_verifier|credential';

function secretKey(): RegExp {
  const extra = process.env.E2E_DASH_REDACT_KEYS;
  return new RegExp(extra ? `${DEFAULT_KEYS}|${extra}` : DEFAULT_KEYS, 'i');
}

function redactValue(v: unknown, re: RegExp): unknown {
  if (Array.isArray(v)) return v.map((x) => redactValue(x, re));
  if (v && typeof v === 'object') {
    const out: Record<string, unknown> = {};
    for (const [k, val] of Object.entries(v as Record<string, unknown>)) {
      out[k] = re.test(k) ? '[redacted]' : redactValue(val, re);
    }
    return out;
  }
  return v;
}

export function redactUrl(raw: string): string {
  const re = secretKey();
  try {
    const u = new URL(raw);
    for (const k of [...u.searchParams.keys()]) if (re.test(k)) u.searchParams.set(k, '[redacted]');
    return u.toString();
  } catch {
    return raw;
  }
}

export function redactBody(text: string, contentType: string): string {
  const re = secretKey();
  if (/json/i.test(contentType) || /^\s*[[{]/.test(text)) {
    try { return JSON.stringify(redactValue(JSON.parse(text), re), null, 2); } catch { /* not JSON */ }
  }
  if (/x-www-form-urlencoded/i.test(contentType)) {
    const p = new URLSearchParams(text);
    for (const k of [...p.keys()]) if (re.test(k)) p.set(k, '[redacted]');
    return p.toString();
  }
  return text;
}

export function redactText(text: string): string {
  return text.replace(/([?&][^=&\s"']*(?:pass|secret|token|key|session|code)[^=&\s"']*=)[^&\s"']*/gi, '$1[redacted]');
}

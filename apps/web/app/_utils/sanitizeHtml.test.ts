import { describe, expect, it } from 'vitest';
import { sanitize, sanitizeForPreview } from './sanitizeHtml';

describe('sanitize', () => {
  it('returns empty for empty input', () => {
    expect(sanitize(null)).toBe('');
  });
  it('removes scripts and event handlers', () => {
    const out = sanitize('<p onclick="x()">hi</p><script>alert(1)</script>');
    expect(out).toBe('<p>hi</p>');
  });
  it('forces safe link attributes and drops javascript: URLs', () => {
    expect(sanitize('<a href="https://a.com">x</a>')).toBe(
      '<a href="https://a.com" target="_blank" rel="noopener noreferrer">x</a>'
    );
    expect(sanitize('<a href="javascript:alert(1)">x</a>')).not.toContain('javascript:');
  });
});

describe('sanitizeForPreview', () => {
  it('strips all tags, collapses whitespace and caps at 200 chars', () => {
    expect(sanitizeForPreview('<p>a   b\n c</p>')).toBe('a b c');
    expect(sanitizeForPreview('x'.repeat(500))).toHaveLength(200);
  });
});

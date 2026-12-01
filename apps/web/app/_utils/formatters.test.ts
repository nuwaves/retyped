import { describe, expect, it } from 'vitest';
import {
  convertToISO8601Duration,
  episodeHasContent,
  extractFirstSentence,
  extractSummaryHeadings,
  formatCompactNumber,
  formatDate,
  formatDuration,
  sanitizeForMetaDescription,
  stripHtml,
  summaryToDescription,
  transcriptToPlainText,
} from './formatters';

describe('formatCompactNumber', () => {
  it('uses the fallback for null and undefined', () => {
    expect(formatCompactNumber(null)).toBe('0');
    expect(formatCompactNumber(undefined, '-')).toBe('-');
  });
  it('formats thousands and millions', () => {
    expect(formatCompactNumber(999)).toBe('999');
    expect(formatCompactNumber(1500)).toBe('1K');
    expect(formatCompactNumber(2_500_000)).toBe('2.5M');
  });
});

describe('formatDuration', () => {
  it('formats h:mm:ss as hours and minutes', () => {
    expect(formatDuration('01:23:45')).toBe('1h 23m');
    expect(formatDuration('00:42:10')).toBe('42m');
  });
  it('returns empty for null and passes other shapes through', () => {
    expect(formatDuration(null)).toBe('');
    expect(formatDuration('42:10')).toBe('42:10');
  });
});

describe('formatDate', () => {
  it('formats in UTC', () => {
    expect(formatDate('2026-03-05T23:30:00Z')).toBe('Mar 5, 2026');
    expect(formatDate('2026-03-05T00:00:00Z', true)).toBe('March 5, 2026');
  });
});

describe('convertToISO8601Duration', () => {
  it('builds ISO 8601 durations', () => {
    expect(convertToISO8601Duration('01:02:03')).toBe('PT1H2M3S');
    expect(convertToISO8601Duration('00:10:00')).toBe('PT10M');
  });
  it('returns undefined for empty or zero durations', () => {
    expect(convertToISO8601Duration(null)).toBeUndefined();
    expect(convertToISO8601Duration('00:00:00')).toBeUndefined();
  });
});

describe('text helpers', () => {
  it('collapses whitespace for meta descriptions', () => {
    expect(sanitizeForMetaDescription('  a\n\n b   c ')).toBe('a b c');
    expect(sanitizeForMetaDescription(null)).toBe('');
  });
  it('extracts markdown headings', () => {
    expect(extractSummaryHeadings('# One\ntext\n## Two  \nnot # heading')).toEqual(['One', 'Two']);
    expect(extractSummaryHeadings(undefined)).toEqual([]);
  });
  it('extracts the first sentence without markdown', () => {
    expect(extractFirstSentence('**Bold** start. Second one.')).toBe('Bold start.');
    expect(extractFirstSentence('no terminator here')).toBe('no terminator here.');
  });
  it('strips tags and decodes common entities', () => {
    expect(stripHtml('<p>Tom &amp; Jerry&nbsp;<b>rule</b></p>')).toBe('Tom & Jerry rule');
  });
});

describe('summaryToDescription', () => {
  it('drops labels, list markers and markdown', () => {
    expect(summaryToDescription('Key Points:\n1. **First** point\n- second point.')).toBe(
      'First point. second point.'
    );
  });
  it('cuts long text at a word boundary with an ellipsis', () => {
    const out = summaryToDescription('word '.repeat(100), 50);
    expect(out.length).toBeLessThanOrEqual(50);
    expect(out.endsWith('…')).toBe(true);
  });
});

describe('episodeHasContent', () => {
  it('needs a summary or a transcript', () => {
    expect(episodeHasContent({})).toBe(false);
    expect(episodeHasContent({ summary: '   ' })).toBe(false);
    expect(episodeHasContent({ summary: 'x' })).toBe(true);
    expect(episodeHasContent({ transcript: [{ text: 'hi' }] })).toBe(true);
  });
});

describe('transcriptToPlainText', () => {
  it('joins speaker turns', () => {
    expect(
      transcriptToPlainText({
        transcript: [{ speaker: 'A', text: 'Hi' }, { text: 'Bye' }, { speaker: 'B' }],
      })
    ).toBe('A: Hi\n\nBye');
  });
  it('prefers the script transcript and returns undefined when empty', () => {
    expect(transcriptToPlainText({ script_transcript: 'script', transcript: 'other' })).toBe('script');
    expect(transcriptToPlainText({})).toBeUndefined();
  });
  it('caps length at a word boundary', () => {
    const out = transcriptToPlainText({ transcript: 'word '.repeat(50) }, 22);
    expect(out).toBe('word word word word');
  });
});

// @vitest-environment jsdom
import { act, createElement } from 'react';
import { createRoot, Root } from 'react-dom/client';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import QuoteFeed from '@/app/(app)/categories/[topicSlug]/components/QuoteFeed';
import TopicEpisodesList from '@/app/(app)/categories/[topicSlug]/components/TopicEpisodesList';

const quote = (id: number) => ({ id, text: `quote ${id}`, podcast_slug: 's', episode_slug: 'e' });
const episode = (id: number) => ({ id, title: `episode ${id}`, slug: 'e', podcast: { slug: 's' }, release_date: '2026-01-01' });
const page = (item: object, next: string | null = null) =>
  new Response(JSON.stringify({ next, results: [item] }));

describe('category lists', () => {
  let box: HTMLDivElement;
  let root: Root;
  let scrollToEnd: () => void;
  const fetchMock = vi.fn<() => Promise<Response>>();

  beforeEach(() => {
    vi.stubGlobal('IS_REACT_ACT_ENVIRONMENT', true);
    vi.stubGlobal('fetch', fetchMock);
    scrollToEnd = () => {};
    // Reports the trigger as visible whenever the test "scrolls".
    vi.stubGlobal(
      'IntersectionObserver',
      class {
        constructor(private callback: (entries: object[]) => void) {}
        observe() {
          scrollToEnd = () => this.callback([{ isIntersecting: true }]);
        }
        disconnect() {}
      }
    );
    box = document.body.appendChild(document.createElement('div'));
    root = createRoot(box);
  });

  afterEach(() => {
    act(() => root.unmount());
    box.remove();
    fetchMock.mockReset();
    vi.unstubAllGlobals();
  });

  const button = () => box.querySelector('button');
  const press = async () => {
    button()!.focus();
    await act(async () => button()!.click());
  };

  const quotes = (total: number) =>
    act(() =>
      root.render(
        createElement(QuoteFeed, {
          topicSlug: 't',
          initialQuotes: [quote(1)] as never,
          totalCount: total,
        })
      )
    );

  it('loads quotes only when the button is tapped', async () => {
    fetchMock.mockResolvedValueOnce(page(quote(2), 'more'));
    quotes(3);
    await act(async () => scrollToEnd());
    expect(fetchMock).not.toHaveBeenCalled();
    expect(button()!.textContent).toBe('Show more quotes');

    await press();
    expect(fetchMock).toHaveBeenCalledTimes(1);
    expect(box.textContent).toContain('quote 2');
    expect(document.activeElement?.textContent).toBe('quote 2');
  });

  it('keeps focus on the button while loading, then announces the error and retries', async () => {
    let fail!: () => void;
    fetchMock.mockReturnValueOnce(
      new Promise((resolve) => (fail = () => resolve(new Response('', { status: 500 }))))
    );
    quotes(2);
    await press();
    expect(button()!.textContent).toBe('Loading...');
    expect(button()!.getAttribute('aria-disabled')).toBe('true');
    expect(document.activeElement).toBe(button());

    await act(async () => fail());
    expect(box.querySelector('[role="alert"]')!.textContent).toBe('Failed to load more quotes.');
    expect(button()!.textContent).toBe('Try again');
    expect(document.activeElement).toBe(button());

    fetchMock.mockResolvedValueOnce(page(quote(2)));
    await press();
    expect(box.querySelector('[role="alert"]')).toBeNull();
    expect(button()).toBeNull();
    expect(box.textContent).toContain('No more quotes');
    expect(document.activeElement?.textContent).toBe('quote 2');
  });

  it('has no button when there are no more quotes', () => {
    quotes(1);
    expect(button()).toBeNull();
    expect(box.textContent).toContain('No more quotes');
  });

  it('still loads episodes on scroll and keeps focus through a retry', async () => {
    fetchMock.mockResolvedValueOnce(new Response('', { status: 500 }));
    act(() =>
      root.render(
        createElement(TopicEpisodesList, {
          topicSlug: 't',
          initialEpisodes: [episode(1)] as never,
          totalCount: 2,
        })
      )
    );
    await act(async () => scrollToEnd());
    expect(box.querySelector('[role="alert"]')!.textContent).toBe('Failed to load more episodes.');

    let succeed!: () => void;
    fetchMock.mockReturnValueOnce(
      new Promise((resolve) => (succeed = () => resolve(page(episode(2)))))
    );
    await press();
    expect(button()!.textContent).toBe('Loading...');
    expect(document.activeElement).toBe(button());

    await act(async () => succeed());
    expect(button()).toBeNull();
    expect(document.activeElement?.getAttribute('aria-label')).toBe('View episode: episode 2');
  });
});

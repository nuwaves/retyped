'use client';

import { useState, useCallback, useEffect, useRef } from 'react';
import EpisodeListItem from '@/app/(app)/shows/[showSlug]/components/EpisodeListItem';
import LoadingSpinner from '@/app/_components/common/LoadingSpinner';
import Button from '@/app/_components/common/Button';
import InfiniteScrollTrigger from '@/app/_components/common/InfiniteScrollTrigger';
import { useInfiniteScroll } from '@/app/_hooks/useInfiniteScroll';
import { appendNew, fetchTopicPage } from '@/app/_lib/topicPages';
import { Episode } from '@/app/_types';

const LOAD_MORE_LIMIT = 20;

interface TopicEpisodesListProps {
  topicSlug: string;
  initialEpisodes: Episode[];
  totalCount: number;
}

export default function TopicEpisodesList({ topicSlug, initialEpisodes, totalCount }: TopicEpisodesListProps) {
  const [episodes, setEpisodes] = useState<Episode[]>(initialEpisodes);
  const [offset, setOffset] = useState(initialEpisodes.length);
  const [isLoading, setIsLoading] = useState(false);
  const [error, setError] = useState(false);
  const [isRetrying, setIsRetrying] = useState(false);
  const [hasMore, setHasMore] = useState(initialEpisodes.length < totalCount);
  const listRef = useRef<HTMLDivElement>(null);
  const retryRef = useRef<HTMLDivElement>(null);
  const [focusIndex, setFocusIndex] = useState<number | null>(null);

  // After a retry, a keyboard user carries on from the first episode just added.
  useEffect(() => {
    if (focusIndex === null) return;
    const index = Math.min(focusIndex, episodes.length - 1);
    listRef.current?.children[index]?.querySelector('a')?.focus({ preventScroll: true });
    setFocusIndex(null);
  }, [focusIndex, episodes.length]);

  const loadMore = useCallback(async () => {
    if (isLoading || !hasMore) return;
    setIsLoading(true);
    setIsRetrying(error);
    setError(false);
    try {
      const data = await fetchTopicPage<Episode>(topicSlug, 'episodes', LOAD_MORE_LIMIT, offset);
      setEpisodes((prev) => appendNew(prev, data.results));
      setOffset((prev) => prev + data.results.length);
      setHasMore(data.next !== null);
      // Only a retry has focus in here; loading on scroll never moves it.
      if (retryRef.current?.contains(document.activeElement)) setFocusIndex(episodes.length);
    } catch {
      setError(true);
    } finally {
      setIsLoading(false);
      setIsRetrying(false);
    }
  }, [isLoading, hasMore, error, topicSlug, offset, episodes.length]);

  const { ref } = useInfiniteScroll({ onLoadMore: loadMore, hasMore, loading: isLoading });

  return (
    <>
      <div ref={listRef} className="flex flex-col gap-4">
        {episodes.map((episode) => (
          <EpisodeListItem key={episode.id} episode={episode} />
        ))}
      </div>

      {(error || isRetrying) && (
        <div ref={retryRef} className="flex flex-col items-center gap-2 py-4">
          {error && (
            <p role="alert" className="text-center text-red-700">
              Failed to load more episodes.
            </p>
          )}
          <Button
            type="button"
            variant="outline"
            className="md:min-h-11! aria-disabled:opacity-60"
            aria-disabled={isLoading}
            onClick={loadMore}
          >
            {isRetrying ? 'Loading...' : 'Try again'}
          </Button>
        </div>
      )}

      {isLoading && !isRetrying && <LoadingSpinner />}

      {hasMore && !isLoading && !error && <InfiniteScrollTrigger triggerRef={ref} />}

      {!hasMore && episodes.length > 0 && (
        <p className="text-center text-gray-600 text-sm py-8">No more episodes</p>
      )}
    </>
  );
}

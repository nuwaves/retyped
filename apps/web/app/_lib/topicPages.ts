import { PaginatedResponse } from '@/app/_types';

/** Fetches a further page of a category's episodes or quotes through the API proxy. */
export async function fetchTopicPage<T>(
  topicSlug: string,
  list: 'episodes' | 'quotes',
  limit: number,
  offset: number
): Promise<PaginatedResponse<T>> {
  // The proxy adds `api/v1/` itself, and the trailing slash when asked to.
  const res = await fetch(
    `/api/proxy/topics/${topicSlug}/${list}?limit=${limit}&offset=${offset}`,
    { headers: { 'X-Trailing-Slash': 'true' } }
  );
  if (!res.ok) throw new Error('Failed to fetch');
  return res.json();
}

/**
 * Appends a page, skipping items already shown: anything published since the
 * first page was rendered pushes older items into the next offset.
 */
export function appendNew<T extends { id: string | number }>(shown: T[], page: T[]): T[] {
  const ids = new Set(shown.map((item) => item.id));
  return [...shown, ...page.filter((item) => !ids.has(item.id))];
}

/** Resolve the citation list shown for a selected answer generation. */

export interface VersionedCitations<T> {
  citations?: T[] | null;
  generations?: Array<{ citations?: T[] | null }> | null;
}

/**
 * Version 0 is the live answer; higher versions index archived generations.
 * A selected generation with no citations yields an empty list: falling back
 * to the live answer would show evidence for a different answer.
 */
export function citationsForVersion<T>(
  message: VersionedCitations<T> | null | undefined,
  versionIndex: number,
): T[] {
  if (!message) return [];
  if (versionIndex <= 0) return [...(message.citations ?? [])];
  return [...(message.generations?.[versionIndex - 1]?.citations ?? [])];
}

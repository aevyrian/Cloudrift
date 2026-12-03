
import { useSyncExternalStore } from 'react';
import type { FeatureContext } from '../contracts.ts';
import { optimisticChange } from './model.ts';

interface State { favorite: boolean; pending: boolean; }
interface Scope {
  generation: number;
  values: ReadonlyMap<string, State>;
  listeners: Set<() => void>;
}
const scopes = new WeakMap<FeatureContext['apiClient'], Scope>();

function getScope(context: FeatureContext) {
  let scope = scopes.get(context.apiClient);
  if (!scope || scope.generation !== context.authGeneration) {
    scope = { generation: context.authGeneration, values: new Map(), listeners: new Set() };
    scopes.set(context.apiClient, scope);
  }
  return scope;
}

export function useFavoriteOverrides(context: FeatureContext) {
  const scope = getScope(context);
  return useSyncExternalStore(listener => {
    scope.listeners.add(listener);
    return () => scope.listeners.delete(listener);
  }, () => scope.values);
}

export async function updateWorkFavorite(context: FeatureContext, workId: string, previous: boolean, favorite: boolean) {
  const scope = getScope(context);
  if (scope.values.get(workId)?.pending) return;
  let pending = true;
  const apply = (value: boolean) => {
    if (context.authGeneration !== context.apiClient.authGeneration()) return;
    scope.values = new Map(scope.values).set(workId, { favorite: value, pending });
    scope.listeners.forEach(listener => listener());
  };
  try {
    await optimisticChange(previous, favorite, apply, async () => {
      const result = await context.apiClient.request<{ favorite: boolean }>('/api/favorites/' + encodeURIComponent(workId), {
        method: 'PUT', body: { favorite },
      });
      pending = false;
      return result.favorite;
    });
  } finally {
    if (pending) {
      pending = false;
      apply(previous);
    }
  }
}

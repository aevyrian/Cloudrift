import type { FeatureRegistry, PackageBSlots, PackageCSlots } from './contracts.ts';
import { packageBSlots } from './packageB.ts';
import { packageCSlots } from './packageC.ts';

export function composeFeatureRegistry(
  packageB: PackageBSlots = {}, packageC: PackageCSlots = {},
): FeatureRegistry {
  return {
    ...packageB,
    ...packageC,
    pages: { ...packageB.pages, ...packageC.pages },
    commandProviders: [...packageB.commandProviders ?? [], ...packageC.commandProviders ?? []],
  };
}

// Integration owns this file. B and C export their slots from their own feature directories.
export const featureRegistry = composeFeatureRegistry(packageBSlots, packageCSlots);


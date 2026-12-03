import { createElement } from 'react';
import type { FeatureContext, PackageCSlots } from './contracts.ts';
import { SubscriptionsPage } from './subscriptions/SubscriptionsPage.tsx';
import { TaskMonitor, TaskQuickView, WorkbenchPage } from './workbench/Workbench.tsx';
import { CommentsDrawer } from './comments/CommentsDrawer.tsx';
import { SettingsPage, settingsCommands } from './settings/SettingsPage.tsx';
import { useDeviceAppearance } from './settings/preferences.ts';
import './settings/package-c.css';

function Monitor({ context }: { context: FeatureContext }) {
  useDeviceAppearance();
  return createElement(TaskMonitor, { context });
}

export const packageCSlots: PackageCSlots = {
  pages: { subscriptions: SubscriptionsPage, workbench: WorkbenchPage, settings: SettingsPage },
  taskQuickView: TaskQuickView,
  taskMonitor: Monitor,
  comments: CommentsDrawer,
  commandProviders: [settingsCommands],
};

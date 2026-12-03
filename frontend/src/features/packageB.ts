
import type { PackageBSlots } from './contracts.ts';
import { FeedPage } from './feed/Feed.tsx';
import { Player } from './player/Player.tsx';
import { LibraryPage } from './library/Gallery.tsx';
import { packageBCatalog } from './library/commands.ts';
import { HistoryPage } from './history/History.tsx';
import { FavoritesPage } from './favorites/Favorites.tsx';
import { AuthorsPage } from './authors/Authors.tsx';

export const packageBSlots: PackageBSlots = {
  pages: { feed: FeedPage, library: LibraryPage, history: HistoryPage, favorites: FavoritesPage, author: AuthorsPage },
  player: Player,
  commandProviders: [packageBCatalog],
};

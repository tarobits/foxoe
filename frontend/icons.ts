/** Share the generated icon catalog with rendering, validation and searchable icon pickers. */
import catalog from '../foxoe/icon_catalog.json';

/** Catalog identifiers plus the FoxOE brand icon; arbitrary paths and URLs are not icons. */
export type IconName = keyof typeof catalog | 'foxoe';
export const iconNames: IconName[] = ['foxoe', ...Object.keys(catalog).sort() as (keyof typeof catalog)[]];
/** Match every normalized query word against a catalog name while retaining catalog order. */
export function matchingIcons(query: string): IconName[] {
  const words = query.toLowerCase().trim().split(/\s+/);
  return iconNames.filter(name => words.every(word => name.includes(word)));
}

/** Desktop sends the key from `models` on generation, even when that row has a placeholder. */
import type { CatalogEntry, CatalogIdentity } from './modelCatalog';
import { legacyModelSlug, localModelSlug } from './modelCatalog';

interface RouterModel extends CatalogIdentity {
  youngRouter?: boolean;
  effortGroup?: string;
  reasoningEffort?: string;
}

export interface GroupMember {
  familyId: string;
  displayName: string;
  thinkingSuffix: string;
  thinkingDisplayName: string;
}

// Compute over the saved roster, including disabled rows, just as the upstream
// placeholder allocator does. A collision disambiguates the whole family:
// the desktop derives each variant id as <familyId>-<thinkingSuffix>.
const idsByRoster = new WeakMap<RouterModel[], Map<string, string>>();

export function nativeCatalogId(model: RouterModel, roster: RouterModel[]): string | undefined {
  if (!model.youngRouter) return undefined;
  let ids = idsByRoster.get(roster);
  if (!ids) {
    const claims = new Map<string, Set<string | undefined>>();
    const groups = new Map<string, { stem: string; rows: RouterModel[] }>();
    const claim = (id: string, owner?: string) => {
      const owners = claims.get(id) ?? new Set();
      owners.add(owner);
      claims.set(id, owners);
    };
    for (const row of roster) {
      const stem = legacyModelSlug(row);
      if (!row.youngRouter || !row.externalModelName) {
        claim(stem);
        claim(localModelSlug(row));
        continue;
      }
      const name = row.externalModelName;
      const family = groups.get(name) ?? { stem, rows: [] };
      family.rows.push(row);
      groups.set(name, family);
      claim(stem, name);
      if (row.effortGroup && row.reasoningEffort) claim(`${stem}-${row.reasoningEffort}`, name);
    }
    ids = new Map();
    for (const [name, { stem, rows }] of groups) {
      const collides = claims.get(stem)!.size > 1 || rows.some(row =>
        row.effortGroup && row.reasoningEffort && claims.get(`${stem}-${row.reasoningEffort}`)!.size > 1);
      // The legacy slug alphabet excludes `_`. A lossless encoding also keeps
      // public routes that differ only by case or punctuation separate.
      const familyId = collides ? `custom-r_${Buffer.from(name).toString('hex')}` : stem;
      for (const row of rows) ids.set(row.name,
        row.effortGroup && row.reasoningEffort ? `${familyId}-${row.reasoningEffort}` : familyId);
    }
    idsByRoster.set(roster, ids);
  }
  return ids.get(model.name);
}

export function nativeGroupMember(model: RouterModel, catalogId: string): GroupMember | undefined {
  const suffix = model.reasoningEffort;
  if (!model.youngRouter || !model.effortGroup || !suffix) return undefined;
  return {
    familyId: catalogId.slice(0, -(suffix.length + 1)),
    displayName: model.effortGroup,
    thinkingSuffix: suffix,
    thinkingDisplayName: suffix === 'xhigh' ? 'Extra High' : suffix[0].toUpperCase() + suffix.slice(1),
  };
}

/** A conversation can still name a tier removed from the last catalog it saw. */
export function nativeRequestForMissingTier<T extends RouterModel>(
  selector: string,
  models: T[],
  catalogIdFor: (model: T) => string | undefined,
): T | undefined {
  const variant = selector.replace(/^models\//, '').match(/^(.+)-(low|medium|high|xhigh|max)$/);
  if (!variant) return undefined;
  const [, family, effort] = variant;
  for (const model of models) {
    if (!model.youngRouter || !model.externalModelName) continue;
    const id = catalogIdFor(model);
    if (!id || (nativeGroupMember(model, id)?.familyId ?? id) !== family) continue;
    // Keep the route and use the requested effort. Young Router selects the
    // closest tier for the deployment, just as it does for a gateway request.
    return { ...model, reasoningEffort: effort };
  }
  return undefined;
}

export function withNativeGroups(catalog: Record<string, unknown>, entries: CatalogEntry[]): Record<string, unknown> {
  const families = new Map<string, GroupMember[]>();
  for (const { nativeGroup: member } of entries) {
    if (!member) continue;
    const levels = families.get(member.familyId) ?? [];
    levels.push(member);
    families.set(member.familyId, levels);
  }
  const groups: Record<string, unknown> = {};
  for (const [familyId, levels] of families) {
    if (levels.length < 2) continue;
    groups[familyId] = {
      displayName: levels[0].displayName,
      supportedThinkingLevels: levels.map(({ thinkingSuffix, thinkingDisplayName }) => ({ thinkingSuffix, thinkingDisplayName })),
      defaultThinkingSuffix: (levels.find(v => v.thinkingSuffix === 'high') ?? levels[Math.floor((levels.length - 1) / 2)]).thinkingSuffix,
    };
  }
  return families.size ? { ...catalog, groupedModels: { ...(catalog.groupedModels as object), ...groups } } : catalog;
}

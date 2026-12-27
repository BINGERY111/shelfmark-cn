import type { MetadataSearchField, QueryTargetOption, SearchMode, TextSearchField } from '../types';

const makeDirectField = (
  key: 'isbn' | 'author' | 'title',
  label: string,
  description: string,
): TextSearchField => ({
  key,
  label,
  type: 'TextSearchField',
  placeholder: `${label}…`,
  description,
});

const GENERAL_QUERY_TARGET: QueryTargetOption = {
  key: 'general',
  label: '综合',
  description: '综合搜索书名、作者、ISBN（中英文通用）',
  source: 'general',
};

const DIRECT_QUERY_TARGETS: QueryTargetOption[] = [
  GENERAL_QUERY_TARGET,
  {
    key: 'isbn',
    label: 'ISBN',
    description: '按 ISBN 精确搜索',
    source: 'direct-field',
    field: makeDirectField('isbn', 'ISBN', '按 ISBN 搜索'),
  },
  {
    key: 'author',
    label: '作者',
    description: '按作者名搜索',
    source: 'direct-field',
    field: makeDirectField('author', '作者', '按作者名搜索'),
  },
  {
    key: 'title',
    label: '书名',
    description: '按书名搜索',
    source: 'direct-field',
    field: makeDirectField('title', '书名', '按书名搜索'),
  },
];

const mapMetadataFieldToTarget = (field: MetadataSearchField): QueryTargetOption => ({
  key: field.key,
  label: field.label,
  description: field.description,
  source: 'provider-field',
  field,
});

export const buildQueryTargets = ({
  searchMode,
  metadataSearchFields = [],
  manualSearchAllowed = false,
}: {
  searchMode: SearchMode;
  metadataSearchFields?: MetadataSearchField[];
  manualSearchAllowed?: boolean;
}): QueryTargetOption[] => {
  if (searchMode === 'direct') {
    return DIRECT_QUERY_TARGETS;
  }

  const targets: QueryTargetOption[] = [
    GENERAL_QUERY_TARGET,
    ...metadataSearchFields.map(mapMetadataFieldToTarget),
  ];

  if (manualSearchAllowed) {
    targets.push({
      key: 'manual',
      label: '直接搜源',
      description: '直接检索各下载源资源',
      source: 'manual',
    });
  }

  return targets;
};

export const getDefaultQueryTargetKey = (targets: QueryTargetOption[]): string => {
  return targets[0]?.key || 'general';
};

/**
 * Resolve a "Search By" key (e.g. from a URL hash) against the live targets.
 *
 * Exact match first, then case-insensitive: built-in keys are lowercase, but a
 * custom metadata provider can declare a camelCase field key.
 */
export const findQueryTarget = (
  targets: QueryTargetOption[],
  key: string | undefined,
): QueryTargetOption | undefined => {
  if (!key) {
    return undefined;
  }
  const exact = targets.find((target) => target.key === key);
  if (exact) {
    return exact;
  }
  const lowered = key.toLowerCase();
  return targets.find((target) => target.key.toLowerCase() === lowered);
};

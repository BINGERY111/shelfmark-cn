// Direct download mode sort options
export const SORT_OPTIONS = [
  { value: 'downloads', label: '最多下载' },
  { value: 'relevance', label: '最相关' },
  { value: 'newest', label: '最新出版' },
  { value: 'oldest', label: '最早出版' },
  { value: 'largest', label: '文件最大' },
  { value: 'smallest', label: '文件最小' },
  { value: 'newest_added', label: '最新收录' },
  { value: 'oldest_added', label: '最早收录' },
];

// Note: Metadata mode sort options are now dynamic per provider
// They come from the /api/config endpoint as metadata_sort_options

// Direct download mode content type options
export const CONTENT_OPTIONS = [
  { value: '', label: '全部类型' },
  { value: 'book_nonfiction', label: '非虚构书籍' },
  { value: 'book_fiction', label: '小说 / 文学' },
  { value: 'book_unknown', label: '其他图书' },
  { value: 'magazine', label: '杂志期刊' },
  { value: 'book_comic', label: '漫画' },
  { value: 'standards_document', label: '标准文档' },
  { value: 'other', label: '其他' },
  { value: 'musical_score', label: '乐谱' },
];

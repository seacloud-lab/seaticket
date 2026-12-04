import React from 'react';
import { getPreviewContent } from '@seafile/seafile-editor';
import { render, screen } from '@testing-library/react';
import ProjectSearchResultListItem from '@/project/main-panel/search/project-search-result-list-item';

jest.mock('@seafile/seafile-editor', () => ({ getPreviewContent: jest.fn() }));
jest.mock('@/project/main-panel/connections/constants', () => ({ CONNECTION_TYPES: [] }));
jest.mock('@/project/utils', () => ({ getResourceIconURL: () => '' }));
jest.mock('@/sea-metadata/utils/column', () => ({ formatWithTimezone: date => date }));

test('renders Discourse Markdown previews as text and highlights literal search terms', () => {
  const content = '**Case[1]** `<em>Example</em>`';
  getPreviewContent.mockReturnValue({ previewText: 'Case[1] <em>Example</em>' });

  const { container } = render(
    <ProjectSearchResultListItem type="discourse_forum" content={content} searchValue="Case[1]" expandItem={() => {}} />,
  );

  expect(getPreviewContent).toHaveBeenCalledWith(content, true, false);
  expect(screen.getByText('Case[1]').className).toBe('font-weight-bold');
  expect(screen.getByText('<em>Example</em>')).toBeTruthy();
  expect(container.querySelector('em')).toBeNull();
});

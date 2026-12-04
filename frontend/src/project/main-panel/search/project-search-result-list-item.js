import React, { useCallback, useMemo } from 'react';
import { getPreviewContent } from '@seafile/seafile-editor';
import dayjs from 'dayjs';
import { CONNECTION_TYPES } from '@/project/main-panel/connections/constants';
import { getResourceIconURL } from '@/project/utils';
import { formatWithTimezone } from '@/sea-metadata/utils/column';

import './project-search-result-list-item.css';

const ProjectSearchResultListItem = ({
  type, id, title, subtitle, content = '', bumped_at = '', searchValue, expandItem
}) => {
  const connectionOption = CONNECTION_TYPES.find(c => c.type === type);
  const detailContent = useMemo(() => {
    if (!content) return '';
    let text = content;
    try {
      text = getPreviewContent(content, true, false)?.previewText || content;
    } catch {
      // Search fragments may start or end in the middle of a Markdown element.
    }
    if (!searchValue) return text;
    const query = searchValue.replace(/[.*+?^${}()|[\]\\]/g, '\\$&');
    return text.split(new RegExp(`(${query})`, 'ig')).map((part, index) => (
      index % 2 === 0 ? part : <span className="font-weight-bold" key={index}>{part}</span>
    ));
  }, [content, searchValue]);

  const handleItemClick = useCallback((event) => {
    event.stopPropagation();
    event.nativeEvent.stopImmediatePropagation();
    expandItem();
  }, [expandItem]);

  const iconSrc = getResourceIconURL(type);
  let altText = '';

  if (type === 'knowledge_base') {
    altText = 'Knowledge Base';
  } else if (type === 'ticket') {
    altText = 'Ticket';
  } else {
    altText = connectionOption ? connectionOption.name : (type || '');
  }

  return (
    <div className="seaqa-project-search-result-list-item" key={id} onClick={handleItemClick}>
      <div className="seaqa-project-search-result-list-item-icon">
        <img src={iconSrc} alt={altText} className="seaqa-project-connection-type-icon" />
      </div>
      <div className="seaqa-project-search-result-list-item-content">
        <div className="seaqa-project-search-result-list-item-title">
          <span className="text-truncate seaqa-project-search-result-list-item-title-content" title={title || ''}>{title || ''}</span>
        </div>
        <div className="seaqa-project-search-result-list-item-path">{subtitle || ''}</div>
        {bumped_at &&
          <div className="seaqa-project-search-result-list-item-time" title={formatWithTimezone(bumped_at)}>
            {dayjs(bumped_at).format('YYYY-MM-DD HH:mm:ss')}
          </div>
        }
        {content &&
          <div className="seaqa-project-search-result-list-item-detail">{detailContent}</div>
        }
      </div>
    </div>
  );
};

export default ProjectSearchResultListItem;

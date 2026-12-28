import React, { useCallback, useMemo } from 'react';
import classnames from 'classnames';
import { IconButton } from '@/components';
import { gettext } from '@/constants';
import { getHttpUrl } from '@/utils/validate/url';
import SimpleLongTextFormatter from '../../../main-panel/connections/components/cell-formatter/long-text-formatter';

import './index.css';

const CustomizeLink = ({
  canPreviewLinkedFile = true,
  mdFiles = [],
  element,
  isShowPopover,
  onLinkClick,
  onHrefClick,
  attributes,
  children,
  editor,
  openDocument,
  openLinksInNewTab,
}) => {

  const file = useMemo(() => {
    if (!Array.isArray(mdFiles) || mdFiles.length === 0) return null;
    return mdFiles.find(file => file.url === element.url);
  }, [mdFiles, element]);

  const onClick = useCallback((event) => {
    event.stopPropagation();
    event.nativeEvent.stopImmediatePropagation();
    openDocument && openDocument(file);
  }, [file, openDocument]);

  const { url } = element;
  if (!file || !url?.startsWith('file:///sea-ticket/')) {
    if (openLinksInNewTab) {
      const destination = getHttpUrl(url, window.location.href);
      return (
        <span className="sf-virtual-link" {...attributes}>
          {destination ? <a href={destination.href} target="_blank" rel="noopener noreferrer">{children}</a> : children}
        </span>
      );
    }
    return (
      <span
        onClick={onLinkClick}
        data-url={url}
        className={classnames('sf-virtual-link', { selected: isShowPopover })}
        {...attributes}
      >
        <a href={url} onClick={onHrefClick}>{children}</a>
      </span>
    );
  }

  return (
    <div className="seaqa-ai-chat-customize-link" onClick={canPreviewLinkedFile && openDocument ? onClick : () => {}}>
      <div className="seaqa-ai-chat-customize-link-header">
        <div className="seaqa-ai-chat-customize-link-name o-hidden">
          <IconButton icon="ai-file" size={16} className="no-hover-bg d-inline-flex" />
          <span className="text-truncate">{file.name}</span>
        </div>
        {canPreviewLinkedFile && (<IconButton className="d-flex" icon="view-issue" size={{ icon: 14 }} title={gettext('View file')} />)}
      </div>
      <SimpleLongTextFormatter
        value={file.content}
        canPreview={false}
        textCount={500}
        className="seaqa-ai-chat-customize-md-link-body"
      />
    </div>
  );
};

export default CustomizeLink;

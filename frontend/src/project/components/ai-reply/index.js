import React, { useCallback, useState, useImperativeHandle, forwardRef, useMemo } from 'react';
import { ELementTypes } from '@seafile/seafile-editor';
import classnames from 'classnames';
import { CustomizeMarkdownViewer as CustomizeMarkdownViewerComponent, LinkVerifiedDialog } from '@/components';
import ResourceDetailsDialog from '@/project/components/resource-details-dialog';
import { hasOwnProperty } from '@/utils/object-utils';
import { getHttpUrl } from '@/utils/validate/url';
import CustomizeDefinition from './customize-definition';
import CustomizeLink from './customize-link';
import CustomizeLinkReference from './customize-link-reference';
import { formatSources, transformMDFileToLink, transformKBToLink, transformTicketToLink, transformReferencesToMarkdown, transformContentForCopy, } from './utils';

import './index.css';

const AIReply = forwardRef(({
  messageId,
  message,
  projectUuid,
  projectName,
  workspaceID,
  className: propsClassName,
  canPreviewLinkedFile = true,
  compact,
  embedded = false,
  openDocument,
  usePublicSourceLinks = false,
  openLinksInNewTab,
  resolveImage,
}, ref) => {
  const [aiMessageType, setAIMessageType] = useState('rich-text');
  const [className, setClassName] = useState('');
  const [isShowResourceDetails, setIsShowResourceDetails] = useState(false);
  const [resource, setResource] = useState(null);
  const [isShowLinkVerifiedDialog, setIsShowLinkVerifiedDialog] = useState(false);

  const { aiReply, aiReplyForCopy, sources, mdFiles } = useMemo(() => {
    if (Object.keys(message).length === 0 || !hasOwnProperty(message, 'ai_reply')) {
      return { aiReply: '', aiReplyForCopy: '', sources: [], mdFiles: [] };
    }

    let value = message.ai_reply || '';
    let aiReplyForCopy = '';

    let sources = formatSources(message.sources, { workspaceID, projectName, usePublicSourceLinks });
    let mdFiles = [];
    value = transformMDFileToLink(value, mdFiles, messageId);
    value = transformKBToLink(value, { workspaceID, projectName, textOnly: embedded });
    value = transformTicketToLink(value, { workspaceID, projectName, textOnly: embedded });

    if (value && messageId === 'typing') {
      const referenceXRegex = /<reference_(\d+)>/g;
      value = value.replace(referenceXRegex, '');
    }
    value = transformReferencesToMarkdown(value, sources);
    aiReplyForCopy = transformContentForCopy(value, { mdFiles, sources });
    const sourcesString = sources
      .map((s, i) => (s.url ? `[${i + 1}]: ${s.url} "${s.title}"` : ''))
      .filter(Boolean)
      .join('\n');
    if (sourcesString) {
      value = value + `\n\n${sourcesString}`;
    }

    return {
      aiReply: value,
      aiReplyForCopy,
      sources,
      mdFiles,
    };
  }, [message, projectName, workspaceID, messageId, usePublicSourceLinks, embedded]);

  const handleConnectionRecord = useCallback((record) => {
    setResource(record);
    setIsShowResourceDetails(true);
  }, []);

  const openConnectionRecord = useCallback((event, record) => {
    if (usePublicSourceLinks) {
      const url = getHttpUrl(record?.url);
      if (url) window.open(url.href, '_blank', 'noopener,noreferrer');
      return;
    }
    handleConnectionRecord(record);
  }, [handleConnectionRecord, usePublicSourceLinks]);

  const closeConnectionRecord = useCallback(() => {
    setResource(null);
    setIsShowResourceDetails(false);
  }, []);

  const options = useMemo(() => {
    return {
      'loading': {
        render: (() => null)()
      },
      [ELementTypes.DEFINITION]: {
        render: (<CustomizeDefinition sources={sources} openDefinitionRecord={openConnectionRecord} />)
      },
      [ELementTypes.LINK_REFERENCE]: {
        render: (<CustomizeLinkReference />)
      },
      [ELementTypes.LINK]: {
        render: (
          <CustomizeLink
            canPreviewLinkedFile={canPreviewLinkedFile}
            openDocument={openDocument}
            openLinksInNewTab={openLinksInNewTab}
            mdFiles={mdFiles}
          />
        )
      }
    };
  }, [sources, mdFiles, canPreviewLinkedFile, openConnectionRecord, openDocument, openLinksInNewTab]);

  const beforeAIReplyRenderCallback = useCallback((value) => {
    const valueCount = value.length;
    if (valueCount === 1 && value[0].type === 'paragraph') {
      setAIMessageType('text');
    } else {
      setAIMessageType('rich-text');
    }
    const lastDom = value[valueCount - 1];
    const lastLink = lastDom?.type === 'paragraph' && lastDom.children.length > 2
      ? lastDom.children[lastDom.children.length - 2] : null;
    setClassName(lastLink?.type === 'link' && lastLink.url?.startsWith('file:///sea-ticket/') ? 'ends-with-link' : '');
  }, []);

  const switchResource = useCallback((step) => {
    const index = sources.findIndex(r => r.key === resource.key);
    if (index === -1) return;

    let newIndex = index + step;
    if (newIndex > sources.length - 1) {
      newIndex = 0;
    }
    if (newIndex < 0) {
      newIndex = sources.length - 1;
    }
    const currentRow = sources[newIndex];
    handleConnectionRecord(currentRow);
  }, [sources, resource, handleConnectionRecord]);

  useImperativeHandle(ref, () => ({
    getAIReply: () => aiReplyForCopy,
  }), [aiReplyForCopy]);

  return (
    <>
      {aiReply && (
        <div className={classnames('seaqa-ai-reply', aiMessageType, className, propsClassName, { 'seaqa-ai-reply--compact': compact })}
          aria-live={openLinksInNewTab && messageId === 'typing' ? 'off' : undefined}>
          <CustomizeMarkdownViewerComponent
            value={aiReply}
            showTOC={false}
            isShowLoading={messageId !== 'typing'}
            options={options}
            beforeRenderCallback={beforeAIReplyRenderCallback}
            onDefinitionClick={openConnectionRecord}
            resolveImage={resolveImage}
            loadImages={messageId !== 'typing'}
          />
        </div>
      )}
      {isShowResourceDetails && !usePublicSourceLinks && (
        <ResourceDetailsDialog
          projectUuid={projectUuid}
          resource={resource}
          isShowIcon={true}
          switchResource={sources.length > 1 ? switchResource : null}
          onToggle={closeConnectionRecord}
        />
      )}
      {isShowLinkVerifiedDialog && (
        <LinkVerifiedDialog link={resource.url} onToggle={() => setIsShowLinkVerifiedDialog(false)} />
      )}
    </>
  );

});

export default AIReply;

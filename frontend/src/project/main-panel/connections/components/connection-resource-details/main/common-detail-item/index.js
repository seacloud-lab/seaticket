import React, { useEffect, useRef } from 'react';
import classnames from 'classnames';
import dayjs from 'dayjs';
import { CustomizeMarkdownViewer } from '@/components';
import { mediaUrl } from '@/constants';
import { formatWithTimezone } from '@/sea-metadata/utils/column';
import { CONNECTION_TYPE } from '../../../../constants';

import './index.css';

const CommonDetailItem = ({ type, detail }) => {
  const ref = useRef(null);
  const contentClassName = type === CONNECTION_TYPE.DISCOURSE_FORUM ? 'seaqa-resource-detail-item-content' : undefined;

  useEffect(() => {
    if (!detail.highlight) return;
    ref.current.scrollIntoView({ behavior: 'smooth', block: 'start', inline: 'nearest' });
  // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);

  return (
    <>
      <div
        className={classnames('seaqa-resource-detail-item', { 'seaqa-connection-resource-highlight': detail.highlight })}
        ref={ref}
      >
        <div className="author-info-wrapper">
          <div className="author-info-left">
            <div className="author-avatar">
              <img alt='' src={`${mediaUrl}avatars/default.png`}/>
            </div>
            <div className="author-name">{detail.author}</div>
          </div>
          <div className="author-time" title={formatWithTimezone(detail.modified_time)}>
            {dayjs(detail.modified_time).format('YYYY-MM-DD HH:mm:ss')}
          </div>
        </div>
        <CustomizeMarkdownViewer className={contentClassName} value={detail.content} showTOC={false} />
      </div>
      <div className="seaqa-resource-detail-item-divider"></div>
    </>
  );
};

export default CommonDetailItem;

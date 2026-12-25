import React, { useCallback, useMemo, useState } from 'react';
import classnames from 'classnames';
import { CustomizeLabel } from '@/components';
import { gettext } from '@/constants';
import ResourceDetailsDialog from '@/project/components/resource-details-dialog';
import { TICKET_TYPE } from '@/project/main-panel/tickets/constants';

import '@/project/main-panel/tickets/components/ticket-settings/link-settings/index.css';

const { projectUuid } = window.app.pageOptions;

const PortalIssueLinkSettings = ({ linkedTicket, linkedRecords, className = 'mb-4' }) => {
  const [isShowDetailsDialog, setIsShowDetailsDialog] = useState(false);
  const title = useMemo(() => linkedRecords?.[linkedTicket]?.title || '', [linkedTicket, linkedRecords]);

  const handleCloseExpand = useCallback(() => {
    setIsShowDetailsDialog(false);
  }, []);

  return (
    <div className={classnames('seaqa-settings-item', className)}>
      <CustomizeLabel icon="link">{gettext('Linked ticket')}</CustomizeLabel>
      <div className="link-settings-content">
        {title && (
          <div className="link-item" onClick={() => setIsShowDetailsDialog(true)}>
            <span className="link-item-name" title={title}>{title}</span>
          </div>
        )}
      </div>
      {isShowDetailsDialog && (
        <ResourceDetailsDialog
          isShowIcon={true}
          projectUuid={projectUuid}
          resource={{ _id: linkedTicket, connection_id: '', type: TICKET_TYPE, key: linkedTicket }}
          onToggle={handleCloseExpand}
        />
      )}
    </div>
  );
};

export default PortalIssueLinkSettings;

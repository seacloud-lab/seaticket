import React from 'react';
import { ModalHeader as DefaultModalHeader } from 'reactstrap';
import { gettext } from '@/constants';
import IconButton from '../icon-button';

import './index.css';

const ModalHeader = ({ children, ...props }) => {
  const isTextTitle = typeof children === 'string' || typeof children === 'number';

  return (
    <DefaultModalHeader {...props} close={
      <button
        type="button"
        className="close seaqa-modal-close"
        data-dismiss="modal"
        aria-label={gettext('Close')}
        title={gettext('Close')}
        onClick={props.toggle}
      >
        <IconButton icon="close" className="seaqa-modal-close-inner" />
      </button>
    }>
      {isTextTitle ? <span className="d-block text-truncate">{children}</span> : children}
    </DefaultModalHeader>
  );
};

export default ModalHeader;

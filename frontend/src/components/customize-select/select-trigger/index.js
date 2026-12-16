import React, { useCallback } from 'react';
import classnames from 'classnames';
import { handleButtonKeyDown } from '@/utils/keyboard-utils';
import Icon from '../../icon';

import './index.css';

const SelectTrigger = ({
  focus,
  disabled,
  highlight = false,
  hasBorder = true,
  className,
  id,
  innerRef,
  selectedValue,
  onClick,
  children,
}) => {

  const onKeyDown = useCallback((event) => {
    if (focus && event.key === 'Enter') return;
    handleButtonKeyDown(event);
  }, [focus]);

  const props = disabled ? {} : { tabIndex: 0, onKeyDown };

  return (
    <div
      ref={innerRef}
      className={classnames('seaqa-select seaqa-customize-select position-relative', className,
        { 'focus': focus },
        { 'disabled': disabled },
        { 'highlighted': highlight },
        { 'border-0': !hasBorder },
      )}
      id={id}
      onClick={onClick}
      { ...props }
    >
      <div className="seaqa-select-container">
        <div className="selected-option">
          {selectedValue}
          <Icon symbol="arrow-down" />
        </div>
      </div>
      {children}
    </div>
  );
};

export default SelectTrigger;

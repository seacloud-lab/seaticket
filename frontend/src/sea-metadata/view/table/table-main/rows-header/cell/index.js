import React, { useRef, useCallback, useMemo } from 'react';
import classnames from 'classnames';
import PropTypes from 'prop-types';
import { Tooltip, Icon } from '@/components';
import { useTypesData, useSubstatesData } from '@/sea-metadata/hooks';
import { checkIsNameColumn, checkIsPriorityColumn } from '@/sea-metadata/utils/column';
import { isFunction } from '@/utils/type-detection';
import { CellType, COLUMNS_ICON_CONFIG, COLUMNS_ICON_NAME, EVENT_BUS_TYPE } from '../../../../../constants';
import { useSeaMetadataContext } from '../../../../../context-provider';
import HeaderDropdownMenu from './dropdown-menu';
import ResizeColumn from './resize-column';

import './index.css';

const Cell = ({
  frozen,
  groupOffsetLeft,
  isLastFrozenCell,
  height,
  isHideTriangle,
  column,
  columnIndex,
  style: propsStyle = null,
  draggingColumnKey,
  draggingColumnIndex,
  dragOverColumnKey,
  view,
  frozenColumnsWidth,
  renameColumn,
  deleteColumn,
  modifyColumnData,
  modifyLocalColumnWidth,
  modifyColumnWidth,
  onMove,
  updateDraggingKey,
  updateDragOverKey,
  onColumnSelectNone,
}) => {
  const context = useSeaMetadataContext();
  const headerCellRef = useRef(null);
  const headerIconRef = useRef(null);
  const dropdownRef = useRef(null);

  const { toggleAllTypes } = useTypesData();
  const { toggleAllSubstates } = useSubstatesData();

  const canEditColumnInfo = (() => {
    if (isHideTriangle) return false;
    if (column.type === CellType.TAGS) return false;
    if (column.type === CellType.TYPE && !isFunction(toggleAllTypes)) return false;
    if (column.type === CellType.SINGLE_SELECT && column?.name === 'substate' && !isFunction(toggleAllSubstates)) return false;
    return context.canModifyColumnData(column);
  })();

  const style = useMemo(() => {
    const { left, width } = column;
    let value = Object.assign({ width, maxWidth: width, minWidth: width, height }, propsStyle);
    if (!frozen) {
      value.left = left + groupOffsetLeft;
    }
    return value;
  // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [frozen, groupOffsetLeft, column, column.left, height, propsStyle]);

  const getWidthFromMouseEvent = useCallback((e) => {
    let right = e.pageX || (e.touches && e.touches[0] && e.touches[0].pageX) || (e.changedTouches && e.changedTouches[e.changedTouches.length - 1].pageX);
    if (e.pageX === 0) {
      right = 0;
    }
    const left = headerCellRef.current.getBoundingClientRect().left;
    return right - left;
  }, []);

  const onDraggingColumnWidth = useCallback((e) => {
    const width = getWidthFromMouseEvent(e);
    if (width > 0) {
      modifyLocalColumnWidth(column, width);
    }
  }, [column, getWidthFromMouseEvent, modifyLocalColumnWidth]);

  const handleColumnWidth = useCallback((e) => {
    const width = getWidthFromMouseEvent(e);
    if (width > 0) {
      modifyColumnWidth(column, Math.max(width, 50));
    }
  }, [column, getWidthFromMouseEvent, modifyColumnWidth]);

  const handleHeaderCellClick = useCallback((column) => {
    context.eventBus.dispatch(EVENT_BUS_TYPE.SELECT_COLUMN, column);
  }, [context]);

  const onContextMenu = useCallback((event) => {
    event.preventDefault();
    event.stopPropagation();
  }, []);

  const onDragStart = useCallback((event) => {
    if (dropdownRef.current && dropdownRef.current.isPopoverShow()) return false;
    const dragData = JSON.stringify({ instanceId: context.id, type: 'sea-metadata-column-order', column_key: column.key, column_frozen: column.frozen });
    event.dataTransfer.effectAllowed = 'move';
    event.dataTransfer.setData('application/drag-sea-metadata-column-order', dragData);
    updateDraggingKey(column.key);
  }, [column, dropdownRef, updateDraggingKey, context]);

  const onDragEnter = useCallback(() => {
    if (!draggingColumnKey) return;
    updateDragOverKey(column.key);
  }, [column, updateDragOverKey, draggingColumnKey]);

  const onDragLeave = useCallback(() => {
    if (!draggingColumnKey) return;
    updateDragOverKey(null);
  }, [updateDragOverKey, draggingColumnKey]);

  const onDragOver = useCallback((event) => {
    if (!draggingColumnKey) return;
    event.preventDefault();
    event.dataTransfer.dropEffect = 'move';
    updateDragOverKey(column.key);
    if (!context.body) return;
    let defaultColumnWidth = 200;
    const offsetX = event.clientX;
    const bounds = context.root?.querySelector('.sea-metadata')?.getBoundingClientRect();
    if (!bounds) return;
    const { width, left, right } = bounds;
    if (width <= 800) {
      defaultColumnWidth = 20;
    }
    if (offsetX > right - defaultColumnWidth) {
      context.body.scrollToRight();
    } else if (offsetX < frozenColumnsWidth + defaultColumnWidth + left) {
      context.body.scrollToLeft();
    } else {
      context.body?.clearHorizontalScroll();
    }
  }, [column, frozenColumnsWidth, updateDragOverKey, draggingColumnKey, context]);

  const onDrop = useCallback((event) => {
    if (!dropdownRef.current || !dropdownRef.current.isPopoverShow()) {
      event.stopPropagation();
      let dragData = event.dataTransfer.getData('application/drag-sea-metadata-column-order');
      if (!dragData) return false;
      dragData = JSON.parse(dragData);
      if (dragData.instanceId !== context.id || dragData.type !== 'sea-metadata-column-order' || !dragData.column_key) return false;
      if (dragData.column_key !== column.key && dragData.column_frozen === column.frozen) {
        onMove && onMove({ key: dragData.column_key }, { key: column.key });
      }
    }
  }, [column, onMove, context]);

  const onDragEnd = useCallback(() => {
    updateDraggingKey(null);
    updateDragOverKey(null);
    context.body?.clearHorizontalScroll();
  }, [updateDraggingKey, updateDragOverKey, context]);

  const onDropDownToggle = useCallback(() => {
    onColumnSelectNone && onColumnSelectNone(column);
  }, [column, onColumnSelectNone]);

  const { key, display_name: name, type } = column;
  const headerIconTooltip = COLUMNS_ICON_NAME[type];
  const canModifyColumnOrder = context.canModifyColumnOrder();
  const isPriorityColumn = checkIsPriorityColumn(column);
  const isProcessingStatusColumn = type === CellType.PROCESSING_STATUS;
  const isIconOnlyColumn = isPriorityColumn || isProcessingStatusColumn || type === CellType.UNREAD_STATUS || type === CellType.REPLY_STATUS;
  const contentClassName = 'sea-metadata-table-column-content sea-metadata-row-header-cell-left d-flex align-items-center text-truncate';

  const cell = (
    <div
      className={classnames('sea-metadata-table-cell column', { 'table-last--frozen': isLastFrozenCell, 'name-column': checkIsNameColumn(column) })}
      ref={headerCellRef}
      style={style}
      id={`${context.id}-column-${key}`}
      onClick={() => handleHeaderCellClick(column, frozen)}
      onContextMenu={onContextMenu}
    >
      <div className={classnames(contentClassName, { 'justify-content-center': isIconOnlyColumn })}>
        <span
          className={classnames({
            'mr-2': !isIconOnlyColumn,
            'w-100 h-100 d-flex align-items-center justify-content-center': isProcessingStatusColumn,
          })}
          id={isProcessingStatusColumn ? undefined : `${context.id}-header-icon-${key}`}
          ref={isProcessingStatusColumn ? headerIconRef : undefined}
          role={isProcessingStatusColumn ? 'img' : undefined}
          aria-label={isProcessingStatusColumn ? headerIconTooltip : undefined}
        >
          <Icon symbol={COLUMNS_ICON_CONFIG[type]} className="sea-metadata-icon sea-metadata-column-icon" />
        </span>
        <Tooltip placement="bottom" target={isProcessingStatusColumn ? headerIconRef : `${context.id}-header-icon-${key}`} trigger="hover">
          {headerIconTooltip}
        </Tooltip>
        {!isIconOnlyColumn && (
          <div className="header-name d-flex">
            <span title={name} className={classnames('header-name-text', { 'double': height === 56 })}>{name}</span>
          </div>
        )}
      </div>
      {canEditColumnInfo && (
        <HeaderDropdownMenu
          ref={dropdownRef}
          column={column}
          view={view}
          renameColumn={renameColumn}
          deleteColumn={deleteColumn}
          modifyColumnData={modifyColumnData}
          onDropDownToggle={onDropDownToggle}
        />
      )}
      {!column.is_width_fixed && (
        <ResizeColumn onDrag={onDraggingColumnWidth} onDragEnd={handleColumnWidth} />
      )}
    </div>
  );

  if (!canModifyColumnOrder || checkIsNameColumn(column) || isIconOnlyColumn) {
    return (
      <div key={key} className="sea-metadata-row-header-cell">
        {cell}
      </div>
    );
  }

  const isOver = dragOverColumnKey === column.key;

  return (
    <div key={key} className="sea-metadata-row-header-cell">
      <div
        draggable="true"
        style={{ opacity: draggingColumnKey === column.key ? 0.2 : 1 }}
        className={classnames('rdg-can-drop', {
          'rdg-dropping rdg-dropping-position': isOver,
          'rdg-dropping-position-left': isOver && draggingColumnIndex > columnIndex,
          'rdg-dropping-position-right': isOver && draggingColumnIndex < columnIndex,
          'rdg-dropping-position-none': isOver && draggingColumnIndex === columnIndex
        })}
        onDragStart={onDragStart}
        onDragEnter={onDragEnter}
        onDragLeave={onDragLeave}
        onDragOver={onDragOver}
        onDrop={onDrop}
        onDragEnd={onDragEnd}
      >
        {cell}
      </div>
    </div>
  );
};

Cell.propTypes = {
  groupOffsetLeft: PropTypes.number,
  height: PropTypes.number,
  column: PropTypes.object,
  columnIndex: PropTypes.number,
  style: PropTypes.object,
  frozen: PropTypes.bool,
  isLastFrozenCell: PropTypes.bool,
  isHideTriangle: PropTypes.bool,
  draggingColumnKey: PropTypes.string,
  draggingColumnIndex: PropTypes.number,
  dragOverColumnKey: PropTypes.string,
  view: PropTypes.object,
  renameColumn: PropTypes.func,
  deleteColumn: PropTypes.func,
  modifyColumnData: PropTypes.func,
  modifyLocalColumnWidth: PropTypes.func,
  updateDraggingKey: PropTypes.func,
  updateDragOverKey: PropTypes.func,
};

export default Cell;

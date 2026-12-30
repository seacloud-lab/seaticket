import React, { useCallback, useMemo, useState } from 'react';
import { Dropdown } from 'reactstrap';
import PropTypes from 'prop-types';
import { CustomizeDropdownMenu, CustomizeDropdownMoreToggle } from '@/components';
import { gettext } from '@/constants';
import { VIEW_TOOL, VIEW_TOOLS } from '../../../constants';
import { useSeaMetadataContext } from '../../../context-provider';
import { FilterSetter, GroupbySetter, SortSetter, HideColumnSetter, RowColorSetter, RowHeightSetter, ManageSetter } from '../../data-process-setter';
import Searcher from '../../searcher';

const TableViewToolbar = ({
  tools = VIEW_TOOLS,
  readOnly, view, collaborators, fixedColumnCount, isMobileView = false,
  modifyFilters, modifySorts, modifyGroupbys, modifyRowColor, modifyRowHeight, modifyHiddenColumns, modifyColumnOrder, modifyViewLock, searchRows
}) => {
  const context = useSeaMetadataContext();
  const [isMoreMenuOpen, setIsMoreMenuOpen] = useState(false);
  const viewType = useMemo(() => view.type, [view]);
  const viewId = useMemo(() => view._id, [view._id]);
  const viewColumns = useMemo(() => {
    if (!view) return [];
    return view.columns;
  }, [view]);

  const filterColumns = useMemo(() => {
    return viewColumns;
  }, [viewColumns]);

  // If the view is locked, disable filtering, sorting, grouping, and other operations
  const isViewLocked = view.is_locked;
  const isReadOnly = readOnly || isViewLocked;

  const toggleMoreMenu = useCallback((event) => {
    const target = event?.target;
    if (target?.closest?.('.popover, .seaqa-select-options-container, .seaqa-select')) return;
    setIsMoreMenuOpen(prev => !prev);
  }, []);

  const searchContent = tools.includes(VIEW_TOOL.SEARCH) && (
    <Searcher viewId={viewId} onChange={searchRows} />
  );

  const operationContent = (
    <>
      {tools.includes(VIEW_TOOL.FILTERS) && view.filters_enabled !== false && (
        <FilterSetter
          wrapperClass="sea-metadata-view-tool-filter"
          target={`${context.id}-sea-metadata-filter-popover`}
          readOnly={isReadOnly}
          filterConjunction={view.filter_conjunction}
          basicFilters={view.basic_filters}
          filters={view.filters}
          columns={filterColumns}
          modifyFilters={modifyFilters}
          collaborators={collaborators}
          viewType={viewType}
        />
      )}
      {tools.includes(VIEW_TOOL.SORTS) && (
        <SortSetter
          wrapperClass="sea-metadata-view-tool-sort"
          target={`${context.id}-sea-metadata-sort-popover`}
          readOnly={isReadOnly}
          sorts={view.sorts}
          type={viewType}
          columns={viewColumns}
          modifySorts={modifySorts}
        />
      )}
      {tools.includes(VIEW_TOOL.GROUPBYS) && !isMobileView && (
        <GroupbySetter
          wrapperClass="sea-metadata-view-tool-groupby"
          target={`${context.id}-sea-metadata-groupby-popover`}
          readOnly={isReadOnly}
          columns={viewColumns}
          groupbys={view.groupbys}
          modifyGroupbys={modifyGroupbys}
        />
      )}
      {tools.includes(VIEW_TOOL.ROW_HEIGHT) && !isMobileView && (
        <RowHeightSetter
          wrapperClass="sea-metadata-view-tool-row-height"
          target={`${context.id}-sea-metadata-row-height-popover`}
          readOnly={isReadOnly}
          rowHeight={view.row_height}
          modifyRowHeight={modifyRowHeight}
        />
      )}
      {tools.includes(VIEW_TOOL.ORDER_HIDDEN) && !isMobileView && (
        <HideColumnSetter
          wrapperClass="sea-metadata-view-tool-hide-column"
          target={`${context.id}-sea-metadata-hide-column-popover`}
          readOnly={isReadOnly}
          columns={viewColumns.slice(fixedColumnCount)}
          hiddenColumns={view.hidden_columns || []}
          modifyHiddenColumns={modifyHiddenColumns}
          modifyColumnOrder={modifyColumnOrder}
        />
      )}
      {tools.includes(VIEW_TOOL.ROW_COLOR) && !isMobileView && (
        <RowColorSetter
          wrapperClass="sea-metadata-view-tool-row-color"
          target={`${context.id}-seaqa-row-color-popover`}
          readOnly={isReadOnly}
          columns={viewColumns}
          colorbys={view.colorbys}
          collaborators={collaborators}
          modifyRowColor={modifyRowColor}
        />
      )}
      {tools.includes(VIEW_TOOL.MANAGE) && (
        <ManageSetter
          readOnly={readOnly}
          view={view}
          modifyViewLock={modifyViewLock}
        />
      )}
    </>
  );

  if (isMobileView) {
    return (
      <>
        {searchContent}
        <Dropdown
          isOpen={isMoreMenuOpen}
          toggle={toggleMoreMenu}
          className="sea-metadata-mobile-view-tools-dropdown"
        >
          <CustomizeDropdownMoreToggle
            isOpen={isMoreMenuOpen}
            title={gettext('More')}
          />
          <CustomizeDropdownMenu className="sea-metadata-mobile-view-tools-menu" end persist>
            <div className="sea-metadata-mobile-view-tools-list">{operationContent}</div>
          </CustomizeDropdownMenu>
        </Dropdown>
      </>
    );
  }

  return <>{searchContent}{operationContent}</>;
};

TableViewToolbar.propTypes = {
  readOnly: PropTypes.bool,
  view: PropTypes.object.isRequired,
  collaborators: PropTypes.array,
  isMobileView: PropTypes.bool,
  modifyFilters: PropTypes.func,
  modifySorts: PropTypes.func,
  modifyGroupbys: PropTypes.func,
  modifyRowHeight: PropTypes.func,
  modifyHiddenColumns: PropTypes.func,
  modifyColumnOrder: PropTypes.func,
};

export default TableViewToolbar;

import { useCallback, useRef, useState, useMemo, useEffect } from 'react';
import classnames from 'classnames';
import { SearchInput, IconButton, CustomizeDropdownItemText, EmptyTip } from '@/components';
import { gettext, KeyCodes, mediaUrl } from '@/constants';
import { useSeaMetadataContext } from '../../../../context-provider';
import { handleButtonKeyDown } from '../../../../utils/keyboard';
import CustomizePopover from '../../../popover/scoped-popover';

import './index.css';

const AllViews = ({
  viewID,
  allViews = [],
  onMove,
  toggleView,
}) => {
  const context = useSeaMetadataContext();
  const [isShowAllViewsPopover, setIsShowAllViewsPopover] = useState(false);
  const [dropRelativePosition, setDropRelativePosition] = useState('');
  const [currentOverViewId, setCurrentOverViewId] = useState('');
  const [searchValue, setSearchValue] = useState('');
  const [maxHeight, setMaxHeight] = useState(window.innerHeight - 100);

  const viewRef = useRef(null);
  const enteredCounter = useRef(0);

  const canManageView = context.getSetting('canManageView', true);

  const onDragStart = useCallback((event, viewId) => {
    event.stopPropagation();
    event.dataTransfer.setDragImage(event.target.parentNode, 10, 10);
    event.dataTransfer.effectAllowed = 'move';
    event.dataTransfer.setData('text/plain', viewId);
    event.dataTransfer.setData('application/sea-metadata-view-instance', context.id);
  }, [context]);

  const onDragEnter = useCallback((event) => {
    event.stopPropagation();
    enteredCounter.current = enteredCounter.current + 1;
  }, []);

  const onDragOver = useCallback((event, viewId) => {
    if (event.dataTransfer.dropEffect === 'copy') return;
    event.stopPropagation();
    event.preventDefault();
    event.dataTransfer.dropEffect = 'move';

    const dropRelativePosition = event.nativeEvent.offsetY <= event.target.clientHeight / 2 ? 'before' : 'after';
    setDropRelativePosition(dropRelativePosition);
    setCurrentOverViewId(viewId);
  }, []);

  const onDragLeave = useCallback((event) => {
    event.stopPropagation();
    enteredCounter.current = enteredCounter.current - 1;
    if (!enteredCounter.current === 0) return;
    setDropRelativePosition('');
    setCurrentOverViewId('');
  }, []);

  const onDrop = useCallback((event, viewId) => {
    enteredCounter.current = 0;
    setDropRelativePosition('');
    setCurrentOverViewId('');
    if (event.dataTransfer.getData('application/sea-metadata-view-instance') !== context.id) return;
    event.stopPropagation();
    event.preventDefault();
    const moveViewID = event.dataTransfer.getData('text/plain');
    if (moveViewID !== viewId) {
      onMove && onMove(moveViewID, viewId, dropRelativePosition);
    }
  }, [dropRelativePosition, onMove, context]);

  const openAllViewsPopover = useCallback(() => {
    setMaxHeight(window.innerHeight - 100);
    setIsShowAllViewsPopover(true);
  }, []);

  const closeAllViewsPopover = useCallback(() => {
    setIsShowAllViewsPopover(false);
    setSearchValue('');
  }, []);

  const views = useMemo(() => {
    if (searchValue) {
      return allViews.filter(v => v.name.toLowerCase().includes(searchValue.toLowerCase()));
    }
    return allViews;
  }, [allViews, searchValue]);

  const onKeyDown = useCallback((event) => {
    if (
      event.keyCode === KeyCodes.ChineseInputMethod ||
        event.keyCode === KeyCodes.LeftArrow ||
        event.keyCode === KeyCodes.RightArrow
    ) {
      event.stopPropagation();
    }
  }, []);

  const onSearchValueChange = useCallback((newSearchValue) => {
    if (searchValue === newSearchValue) return;
    setSearchValue(newSearchValue);
  }, [searchValue]);

  useEffect(() => {
    if (!isShowAllViewsPopover) return;
    const updateMaxHeight = () => {
      setMaxHeight(window.innerHeight - 100);
    };
    window.addEventListener('resize', updateMaxHeight);
    return () => {
      window.removeEventListener('resize', updateMaxHeight);
    };
  }, [isShowAllViewsPopover]);

  return (
    <>
      <span className="sea-metadata-all-views-btn-wrapper">
        <IconButton
          icon="arrow-down"
          role="button"
          tabIndex={0}
          aria-expanded={isShowAllViewsPopover}
          className="sea-metadata-all-views-btn"
          ref={viewRef}
          onClick={openAllViewsPopover}
          onKeyDown={handleButtonKeyDown}
        >
          {gettext('All views')}
        </IconButton>
      </span>
      {isShowAllViewsPopover && (
        <CustomizePopover
          target={viewRef}
          className="sea-metadata-all-views-popover"
          hidePopover={closeAllViewsPopover}
          hidePopoverWithEsc={closeAllViewsPopover}
        >
          <div className={classnames('sea-metadata-all-views-container', { 'pb-2': views.length === 0 })} style={{ maxHeight }}>
            <div className="sea-metadata-all-views-search-wrapper">
              <SearchInput
                autoFocus={true}
                isShowSearchIcon={true}
                isShowClearIcon={searchValue ? true : false}
                onClear={() => setSearchValue('')}
                value={searchValue}
                size={32}
                placeholder={gettext('Search view')}
                onKeyDown={onKeyDown}
                onChange={onSearchValueChange}
              />
            </div>
            <div className="sea-metadata-all-views-content-wrapper" >
              {views.map(view => {
                return (
                  <div
                    key={view._id}
                    onClick={() => {
                      toggleView(view._id);
                      closeAllViewsPopover();
                    }}
                    className={classnames('sea-metadata-all-views-item', {
                      'sea-metadata-all-views-item-next-position-before': dropRelativePosition === 'before' && currentOverViewId === view._id,
                      'sea-metadata-all-views-item-next-position-after': dropRelativePosition === 'after' && currentOverViewId === view._id,
                    })}
                    onDragStart={(event) => {onDragStart(event, view._id);}}
                    onDragEnter={onDragEnter}
                    onDragOver={(event) => {onDragOver(event, view._id);}}
                    onDragLeave={(event) => {onDragLeave(event, view._id);}}
                    onDrop={(event) => {onDrop(event, view._id);}}
                  >
                    <div className="sea-metadata-all-views-item-left text-truncate" draggable={true} title={view.name}>
                      {canManageView && (<IconButton icon="drag" className="sea-metadata-all-views-item-drag-btn mr-3" />)}
                      <CustomizeDropdownItemText>{view.name}</CustomizeDropdownItemText>
                    </div>
                    <IconButton icon={view._id === viewID ? 'check-mark' : ''} className="no-hover-bg" />
                  </div>
                );
              })}
              {views.length === 0 && (
                <EmptyTip src={`${mediaUrl}img/no-results.png`} text={gettext('No results')} />
              )}
            </div>
          </div>
        </CustomizePopover>
      )}
    </>
  );
};

export default AllViews;

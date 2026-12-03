import { useCallback, useEffect, useMemo, useRef, useState, useLayoutEffect } from 'react';
import classNames from 'classnames';
import { IconButton, CustomizeNameDialog } from '@/components';
import { gettext } from '@/constants';
import { useViewsData } from '@/sea-metadata/hooks';
import { handleButtonKeyDown } from '@/sea-metadata/utils/keyboard';
import { isFunction } from '@/utils/type-detection';
import { useSeaMetadataContext } from '../../../context-provider';
import AllViews from './all-views';
import ViewItem from './view-item';

import './index.css';
import './view-buttons.css';

const Views = ({ view, toggleView, hideScrollControls = false }) => {
  const context = useSeaMetadataContext();
  const [canScrollPrev, setCanScrollPrev] = useState(false);
  const [canScrollNext, setCanScrollNext] = useState(false);
  const [canViewsScroll, setViewsScroll] = useState(true);
  const [tabStripWidth, setTabStripWidth] = useState(0);
  const [popoverViewID, setPopoverViewID] = useState(null);
  const [isShowViewNameDialog, setIsShowViewNameDialog] = useState(false);

  const isRenameRef = useRef(false);
  const viewsRef = useRef(null);
  const viewsNavContainerRef = useRef(null);
  const leftScrollOverlayRef = useRef(null);
  const rightScrollOverlayRef = useRef(null);
  const addViewRef = useRef(null);
  const initialScrollDoneRef = useRef(false);

  const { isLoading, viewsData, viewID, insertView, modifyView, moveView, duplicateView, deleteView, getViewById } = useViewsData();
  const loadedViewID = view?._id;

  const allViews = useMemo(() => {
    if (isLoading) return [];
    const { navigation, views } = viewsData;
    if (!navigation || !views) return [];
    return navigation.map(n => {
      const curView = views.find(v => v._id === n._id);
      if (curView._id === view._id) return { ...curView, is_locked: view.is_locked };
      return curView;
    });
  }, [isLoading, viewsData, view]);

  const canInsertView = useMemo(() => context.canInsertView(), [context]);

  const openViewNameDialog = useCallback((isRename) => {
    isRenameRef.current = Boolean(isRename);
    setIsShowViewNameDialog(true);
  }, []);

  const closeViewNameDialog = useCallback(() => {
    isRenameRef.current = false;
    setIsShowViewNameDialog(false);
  }, []);

  const checkAvailableScrollType = useCallback(() => {
    const { clientWidth, scrollWidth, scrollLeft } = viewsNavContainerRef.current;
    setTabStripWidth(clientWidth);
    // Measure the space tabs would have without the “All views” button.
    const views = viewsRef.current;
    const { paddingLeft, paddingRight } = window.getComputedStyle(views);
    const horizontalPadding = parseFloat(paddingLeft) + parseFloat(paddingRight);
    const availableWidth = views.clientWidth - horizontalPadding - (addViewRef.current?.offsetWidth || 0);
    const needsAllViews = scrollWidth > Math.round(availableWidth);
    setViewsScroll(needsAllViews);
    setCanScrollPrev(scrollLeft > 0);
    setCanScrollNext(scrollLeft + clientWidth + 1 < scrollWidth);
    return needsAllViews;
  }, []);

  const onWheel = useCallback((event) => {
    if (hideScrollControls) return;
    const { wheelDeltaX, wheelDeltaY } = event.nativeEvent;
    // Mouse wheel scrolls, wheelDeltaY is not 0, wheelDeltaX is 0 (scroll up and down)
    if (wheelDeltaY !== 0 && wheelDeltaX === 0) {
      let tablesScrollLeft = viewsNavContainerRef.current.scrollLeft - wheelDeltaY;
      if (tablesScrollLeft <= 0 && viewsNavContainerRef.current.scrollLeft > 0) {
        viewsNavContainerRef.current.scrollLeft = 0;
        return;
      }
      if (tablesScrollLeft > 0 && tablesScrollLeft < viewsNavContainerRef.current.clientWidth) {
        viewsNavContainerRef.current.scrollLeft = tablesScrollLeft;
      }
    }
  }, [hideScrollControls]);

  const onScrollControlClick = useCallback((direction, event) => {
    const container = viewsNavContainerRef.current;
    const { clientWidth, scrollWidth } = container;
    const left = direction === 'right' ? scrollWidth - clientWidth : 0;
    if (event.detail === 0) {
      const edgeTab = direction === 'right' ? container.lastElementChild : container.firstElementChild;
      edgeTab?.focus({ preventScroll: true });
    }
    const reducedMotion = window.matchMedia?.('(prefers-reduced-motion: reduce)')?.matches;
    container.scrollTo({ left, behavior: reducedMotion ? 'auto' : 'smooth' });
  }, []);

  const updateScrollBySelectView = useCallback((container, selectedTab) => {
    const { clientWidth, scrollWidth, scrollLeft } = container;
    const maxScroll = scrollWidth - clientWidth;
    if (maxScroll <= 0) return;

    const viewportLeft = container.getBoundingClientRect().left + container.clientLeft;
    const viewportRight = viewportLeft + clientWidth;
    const leftOverlay = leftScrollOverlayRef.current?.getBoundingClientRect();
    const rightOverlay = rightScrollOverlayRef.current?.getBoundingClientRect();
    const leftInset = leftOverlay && leftOverlay.left < viewportRight
      ? Math.max(0, Math.min(viewportRight, leftOverlay.right) - viewportLeft) : 0;
    const rightInset = rightOverlay && rightOverlay.right > viewportLeft
      ? Math.max(0, viewportRight - Math.max(viewportLeft, rightOverlay.left)) : 0;
    const { left, right } = selectedTab.getBoundingClientRect();
    const tabStart = left - viewportLeft + scrollLeft;
    const tabEnd = right - viewportLeft + scrollLeft;

    // At the ends of the strip, the corresponding overlay is hidden.
    const isVisibleAt = (position) => {
      const visibleStart = position > 0 ? leftInset : 0;
      const visibleEnd = clientWidth - (position + 1 < maxScroll ? rightInset : 0);
      return tabStart - position >= visibleStart - 1 && tabEnd - position <= visibleEnd + 1;
    };
    if (isVisibleAt(scrollLeft)) return;

    const firstVisibleScroll = Math.ceil(tabEnd - clientWidth + rightInset);
    const lastVisibleScroll = Math.floor(tabStart - leftInset);
    const nearestScroll = Math.max(0, Math.min(maxScroll, Math.max(firstVisibleScroll, Math.min(scrollLeft, lastVisibleScroll))));
    const visibleScroll = [nearestScroll, 0, maxScroll].find(isVisibleAt);
    // If the tab cannot fit, reveal its leading edge.
    container.scrollLeft = visibleScroll ?? lastVisibleScroll;
  }, []);

  const selectViewFromPopover = useCallback((id) => {
    toggleView(id);
    setPopoverViewID(id);
  }, [toggleView]);

  useLayoutEffect(() => {
    const needsAllViews = checkAvailableScrollType();
    if (needsAllViews !== canViewsScroll) return;

    const selectedFromPopover = popoverViewID !== null && popoverViewID === viewID;
    if (popoverViewID !== null) setPopoverViewID(null);
    // The tools can narrow the tab strip once the selected view's metadata loads.
    const shouldScrollInitially = !initialScrollDoneRef.current && viewID && viewID === loadedViewID;
    if (!shouldScrollInitially && !selectedFromPopover) return;

    const container = viewsNavContainerRef.current;
    const selectedTab = container.querySelector('.sea-metadata-view-item[aria-current="true"]');
    if (!selectedTab || !container.clientWidth) return;

    if (shouldScrollInitially) initialScrollDoneRef.current = true;
    updateScrollBySelectView(container, selectedTab);
    checkAvailableScrollType();
  }, [
    allViews, canInsertView, canViewsScroll, hideScrollControls, viewID, loadedViewID,
    popoverViewID, tabStripWidth, updateScrollBySelectView, checkAvailableScrollType,
  ]);

  useEffect(() => {
    if (typeof ResizeObserver === 'undefined') return undefined;
    const observer = new ResizeObserver(checkAvailableScrollType);
    observer.observe(viewsRef.current);
    observer.observe(viewsNavContainerRef.current);
    return () => observer.disconnect();
  }, [checkAvailableScrollType]);

  const deleteAble = allViews.length > 1 && context.canDeleteView();
  const moveAble = context.canMoveView();
  const duplicateAble = context.canDuplicateView();
  const modifyAble = context.canModifyView();
  const canSelectView = isFunction(toggleView);
  const showScrollControls = canViewsScroll && !hideScrollControls;

  return (
    <>
      <div className="sea-metadata-views" ref={viewsRef}>
        {showScrollControls && (
          <div className="sea-metadata-views-nav-scroll-btns sea-metadata-views-nav-scroll-btns-left" ref={leftScrollOverlayRef}>
            {canScrollPrev && (
              <IconButton
                icon="arrow-left"
                className="scroll-control-btn"
                role="button"
                tabIndex={0}
                onKeyDown={handleButtonKeyDown}
                onClick={(event) => onScrollControlClick('left', event)}
                title={gettext('Scroll to the left')}
                aria-label={gettext('Scroll to the left')}
              />
            )}
          </div>
        )}
        <div
          ref={viewsNavContainerRef}
          onScroll={checkAvailableScrollType}
          onWheel={onWheel}
          className={classNames('sea-metadata-views-nav-container', { 'no-scroll': hideScrollControls, 'mr-2': canViewsScroll })}
        >
          {allViews.map(v => (
            <ViewItem
              key={v._id}
              isSelect={canSelectView && v._id === viewID}
              view={v}
              modifyAble={modifyAble}
              deleteAble={deleteAble}
              moveAble={moveAble}
              duplicateAble={duplicateAble}
              onSelect={toggleView}
              onModify={() => openViewNameDialog(true)}
              onMove={moveView}
              onDelete={deleteView}
              onDuplicate={duplicateView}
            />
          ))}
        </div>
        {showScrollControls && (
          <div className="sea-metadata-views-nav-scroll-btns sea-metadata-views-nav-scroll-btns-right" ref={rightScrollOverlayRef}>
            {canScrollNext && (
              <IconButton
                icon="arrow-right"
                className="scroll-control-btn"
                role="button"
                tabIndex={0}
                onKeyDown={handleButtonKeyDown}
                onClick={(event) => onScrollControlClick('right', event)}
                title={gettext('Scroll to the right')}
                aria-label={gettext('Scroll to the right')}
              />
            )}
          </div>
        )}
        {canViewsScroll && (
          <AllViews
            viewID={viewID}
            allViews={allViews}
            onMove={moveView}
            toggleView={selectViewFromPopover}
          />
        )}
        {canInsertView &&
          <div className="sea-metadata-add-view-wrapper" ref={addViewRef}>
            <IconButton
              icon="plus"
              className="mx-2"
              role="button"
              tabIndex={0}
              onKeyDown={handleButtonKeyDown}
              onClick={() => openViewNameDialog()}
              title={gettext('Add view')}
              aria-label={gettext('Add view')}
            />
          </div>
        }
      </div>
      {isShowViewNameDialog && (
        <CustomizeNameDialog
          title={isRenameRef.current ? gettext('Rename view') : gettext('New view')}
          value={isRenameRef.current ? (getViewById(view._id)?.name || '') : ''}
          onToggle={closeViewNameDialog}
          onSubmit={isRenameRef.current ? (name) => modifyView(view._id, { name }) : insertView}
        />
      )}
    </>
  );
};

export default Views;

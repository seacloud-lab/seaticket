import React, { useCallback, useEffect, useRef, useState } from 'react';
import { IconButton, SearchInput } from '@/components';
import { gettext, KeyCodes } from '@/constants';
import { handleButtonKeyDown } from '@/utils/keyboard-utils';
import { EVENT_BUS_TYPE } from '../../constants';
import { useSeaMetadataContext } from '../../context-provider';

import './index.css';

const Searcher = ({ viewId, onChange }) => {
  const context = useSeaMetadataContext();
  const [isSearchActive, setIsSearchActive] = useState(false);
  const searchInputRef = useRef(null);
  const lastViewId = useRef('');

  const onToggleSearch = useCallback(() => {
    setIsSearchActive(!isSearchActive);
  }, [isSearchActive]);

  const onClear = useCallback(() => {
    setIsSearchActive(false);
    onChange && onChange('');
  }, [onChange]);

  const onKeyDown = useCallback((e) => {
    if (e.keyCode === KeyCodes.Escape) {
      e.preventDefault();
      onClear();
    }
  }, [onClear]);

  const onReSearch = useCallback(() => {
    if (!isSearchActive || !searchInputRef.current) return;
    const searchValue = searchInputRef.current.getSearchValue();
    onChange && onChange(searchValue);
  }, [isSearchActive, onChange]);

  useEffect(() => {
    const unsubscribeStartSearch = context.eventBus.subscribe(EVENT_BUS_TYPE.START_SEARCH_ROWS, () => {
      setIsSearchActive(true);
    });
    const unsubscribeClearSearch = context.eventBus.subscribe(EVENT_BUS_TYPE.CLEAR_SEARCH_ROWS, onClear);
    const unsubscribeReSearch = context.eventBus.subscribe(EVENT_BUS_TYPE.RE_SEARCH_ROWS, onReSearch);
    return () => {
      unsubscribeStartSearch();
      unsubscribeClearSearch();
      unsubscribeReSearch();
    };
  }, [onClear, onReSearch, context]);

  useEffect(() => {
    if (lastViewId.current === viewId) return;
    lastViewId.current = viewId;
    setIsSearchActive(false);
  }, [viewId]);

  return (
    <div className="sea-metadata-searcher-container">
      {!isSearchActive &&
        <IconButton
          icon="search"
          role="button"
          tabIndex={0}
          onClick={onToggleSearch}
          onKeyDown={handleButtonKeyDown}
          title={gettext('Search')}
          aria-label={gettext('Search')}
        />
      }
      {isSearchActive && (
        <SearchInput
          ref={searchInputRef}
          className="sea-metadata-search-input-wrapper"
          autoFocus={true}
          isShowClearIcon={true}
          size={28}
          placeholder={gettext('Search')}
          onKeyDown={onKeyDown}
          onClear={onClear}
          onChange={onChange}
        />
      )}
    </div>
  );
};

export default Searcher;

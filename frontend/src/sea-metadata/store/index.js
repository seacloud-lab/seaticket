import deepCopy from 'deep-copy';
import { getType, isFunction } from '@/utils/type-detection';
import { EVENT_BUS_TYPE, PER_LOAD_NUMBER } from '../constants';
import { Metadata, Row } from '../models';
import { getColumnByKey, getColumnByName, normalizeColumns } from '../utils/column';
import { getRowById, getRowsByIds } from '../utils/row';
import DataProcessor from './data-processor';
import LocalOperator from './local-operator';
import {
  Operation, LOCAL_APPLY_OPERATION_TYPE, NEED_APPLY_AFTER_SERVER_OPERATION, OPERATION_TYPE,
  UNDO_OPERATION_TYPE, RE_SEARCH_ROWS_OPERATION, NEED_LOADING_OPERATION,
} from './operations';
import ServerOperator from './server-operator';

class Store {

  constructor(props) {
    this.context = props.context;
    this.dataProcessor = new DataProcessor(this.context);
    this.viewId = props.viewId;
    this.data = null;
    this.startIndex = 0;
    this.pendingPage = null;
    this.redos = [];
    this.undo = [];
    this.pendingOperations = [];
    this.settledRowUpdates = {};
    this.isSendingOperation = false;
    this.isReadonly = false;
    this.serverOperator = new ServerOperator(this.context);
    this.localOperator = new LocalOperator(this.context);
    this.collaborators = props.collaborators || [];
    this.dataDidMount = props.dataDidMount || null;
    this.tagsData = props?.tagsData || {};
    this.typesData = props?.typesData || {};
    this.customersData = props?.customersData || {};
    this.columnOrderRules = props?.columnOrderRules || null;
    this.columnWidthRules = props?.columnWidthRules || null;
    this.notDisplayColumns = props?.notDisplayColumns || [];
    this.shouldRemoveRowAfterUpdate = props.shouldRemoveRowAfterUpdate;
    this.onOperationError = props.onOperationError;
    this.mounted = true;
    this.loadVersion = 0;
  }

  destroy = () => {
    this.loadVersion += 1;
    this.serverOperator.destroy();
    this.viewId = '';
    this.data = null;
    this.initStartIndex();
    this.redos = [];
    this.undo = [];
    this.pendingOperations = [];
    this.settledRowUpdates = {};
    this.isSendingOperation = false;
    this.dataDidMount = null;
    this.tagsData = {};
    this.typesData = {};
    this.customersData = {};
    this.notDisplayColumns = [];
    this.mounted = false;
  };

  initStartIndex = () => {
    this.startIndex = 0;
    this.pendingPage = null;
  };

  async recalculate() {
    if (!this.mounted) return;
    this.dataProcessor.run(this.data, {
      collaborators: this.collaborators,
      username: this.context.getUsername(),
      typesData: this.typesData,
      tagsData: this.tagsData
    });
  }

  async recalculateView() {
    while (this.shouldLoadRemainingRows()) {
      try {
        if (!await this.appendNextPage(PER_LOAD_NUMBER)) break;
      } catch {
        if (this.data) this.data.hasIncompleteResults = true;
        break;
      }
    }
    if (this.data?.hasIncompleteResults && !this.shouldLoadRemainingRows()) {
      this.data.hasIncompleteResults = false;
    }
    return this.recalculate();
  }

  async loadMetadata(view, limit, isForceReload = false) {
    if (!view) {
      throw Error('View_not_exist');
    }
    if (!this.mounted) return;
    const version = ++this.loadVersion;
    return this.context.getMetadata({ view_id: this.viewId, start: this.startIndex, limit, is_reload: isForceReload })?.then(res => {
      if (!this.mounted || version !== this.loadVersion) return;
      const rows = res?.data?.rows || [];
      const columnsWidth = this.context.localStorage.getItem('columns_width') || {};
      const columns = normalizeColumns(res?.data?.columns || [], columnsWidth, this.columnOrderRules);
      const linked_records = res?.data?.linked_records || {};
      const errorMsg = res?.data?.error_msg || '';
      let data = new Metadata({
        rows,
        columns,
        view,
        columnWidthRules: this.columnWidthRules,
        notDisplayColumns: this.notDisplayColumns,
        linked_records,
        error_msg: errorMsg,
      });
      data.view.rows = data.row_ids;
      const loadedCount = rows.length;
      data.hasMore = Boolean(res?.data?.has_more);
      this.data = data;
      this.startIndex += loadedCount;
      if (isFunction(this.dataDidMount)) {
        this.dataDidMount(this.data);
      }
      return this.recalculateView();
    });
  }

  async load(limit = PER_LOAD_NUMBER) {
    if (!this.mounted) return;
    return this.context.getView(this.viewId).then(res => {
      if (!this.mounted) return;
      const view = res?.data?.view;
      return this.loadMetadata(view, limit);
    });
  }

  async reload(limit = PER_LOAD_NUMBER) {
    if (!this.mounted || !this.data) return;
    this.initStartIndex();
    return this.loadMetadata(this.data.view, limit, true);
  }

  async loadMore(limit) {
    const appended = await this.appendNextPage(limit);
    const completedPartialView = this.data?.hasIncompleteResults && !this.data.hasMore;
    if (!appended && !completedPartialView) return;
    if (completedPartialView) this.data = { ...this.data, hasIncompleteResults: false };
    this.recalculate();
    this.context.eventBus.dispatch(EVENT_BUS_TYPE.LOCAL_DATA_CHANGED);
    this.context.eventBus.dispatch(EVENT_BUS_TYPE.RE_SEARCH_ROWS);
  }

  async appendNextPage(limit) {
    if (!this.data || !this.mounted) return false;
    const start = this.startIndex;
    const version = this.loadVersion;
    if (this.pendingPage?.start === start && this.pendingPage.version === version) return this.pendingPage.promise;

    const page = { start, version };
    this.pendingPage = page;
    page.promise = this.appendPage(page, limit).catch(error => {
      if (this.pendingPage === page && this.startIndex === start && version === this.loadVersion) throw error;
      return false;
    });
    try {
      return await page.promise;
    } finally {
      if (this.pendingPage === page) this.pendingPage = null;
    }
  }

  async appendPage(page, limit) {
    const { start, version } = page;
    const res = await this.context.getMetadata({ view_id: this.viewId, start, limit });
    if (!this.data || !this.mounted || this.pendingPage !== page || this.startIndex !== start || version !== this.loadVersion) return false;
    const linked_records = res?.data?.linked_records || {};
    let rows = res?.data?.rows || [];
    if (!Array.isArray(rows) || rows.length === 0) {
      this.data.hasMore = false;
      return false;
    }
    rows = rows.map(r => new Row(r));

    rows.forEach(row => {
      if (!this.data.row_ids.includes(row._id)) {
        this.data.row_ids.push(row._id);
        this.data.rows.push(row);
      }
      this.data.id_row_map[row._id] = row;
    });
    const loadedCount = rows.length;
    this.data.hasMore = Boolean(res?.data?.has_more);
    this.data.rowsCount = this.data.row_ids.length;
    this.data.linked_records = { ...this.data.linked_records, ...linked_records };
    this.startIndex = this.startIndex + loadedCount;
    return true;
  }

  async updateRowData(newRowId) {
    const res = await this.context.getRowsByIds(this.repoId, [newRowId]);
    if (!this.mounted || !this.data || !res || !res.data) {
      return;
    }
    const newRow = res.data.results[0];
    const rowIndex = this.data.rows.findIndex(row => row._id === newRowId);
    this.data.id_row_map[newRowId] = newRow;
    this.data.rows[rowIndex] = newRow;
    this.recalculate();
  }

  clearData() {
    if (!this.data || !this.mounted) return;

    this.data.rows = [];
    this.data.row_ids = [];
    this.data.id_row_map = {};
    this.data.hasMore = false;
    this.data.rowsCount = this.data.row_ids.length;
    this.data.linked_records = {};
    this.startIndex = 0;
    this.recalculate();
    this.data = deepCopy(this.data);
    this.context.eventBus.dispatch(EVENT_BUS_TYPE.LOCAL_DATA_CHANGED);
    this.context.eventBus.dispatch(EVENT_BUS_TYPE.RE_SEARCH_ROWS);
  }

  async updateDataAttribute(attribute, isReplace = false) {
    if (!this.data || !this.mounted) return;
    Object.keys(attribute).forEach(key => {
      if (isReplace) {
        this.data[key] = attribute[key];
      } else {
        const attributeType = getType(this.data[key]);
        if (attributeType === 'Object') {
          this.data[key] = { ...this.data[key], ...attribute[key] };
        }
      }
    });
  }

  createOperation(op) {
    return new Operation(op);
  }

  applyOperation(operation, undoRedoHandler = { handleUndo: true }) {
    if (!this.mounted || !this.data) return;
    const { op_type } = operation;
    operation.undo_redo_handler = undoRedoHandler;

    if (NEED_LOADING_OPERATION.includes(op_type)) {
      this.context.eventBus.dispatch(EVENT_BUS_TYPE.LOADING, true);
    }

    if (!NEED_APPLY_AFTER_SERVER_OPERATION.includes(op_type)) {
      this.handleUndoRedos(undoRedoHandler, operation);
      this.data = deepCopy(operation.apply(this.data, this.context));
      this.syncOperationOnData(operation);
      this.context.eventBus.dispatch(EVENT_BUS_TYPE.LOCAL_DATA_CHANGED);
    }

    if (LOCAL_APPLY_OPERATION_TYPE.includes(op_type)) {
      this.localOperator.applyOperation(operation);
    } else {
      this.addPendingOperations(operation);
    }

    if (op_type === OPERATION_TYPE.MODIFY_FILTERS) {
      this.context.eventBus.dispatch(EVENT_BUS_TYPE.CLEAR_SEARCH_ROWS);
    } else if (RE_SEARCH_ROWS_OPERATION.includes(op_type)) {
      this.context.eventBus.dispatch(EVENT_BUS_TYPE.RE_SEARCH_ROWS);
    }
  }

  addPendingOperations(operation) {
    this.pendingOperations.push(operation);
    this.startSendOperation();
  }

  startSendOperation() {
    if (this.isSendingOperation || this.pendingOperations.length === 0) {
      return;
    }
    this.isSendingOperation = true;
    this.context.eventBus.dispatch(EVENT_BUS_TYPE.SAVING);
    this.sendNextOperation();
  }

  sendNextOperation() {
    if (!this.mounted) return;
    if (this.pendingOperations.length === 0) {
      this.isSendingOperation = false;
      this.settledRowUpdates = {};
      this.context.eventBus.dispatch(EVENT_BUS_TYPE.SAVED);
      return;
    }
    const operation = this.pendingOperations.shift();
    this.rebaseOperationOldData(operation);
    this.serverOperator.applyOperation(operation, { data: this.data, typesData: this.typesData, tagsData: this.tagsData }, this.sendOperationCallback);
  }

  sendOperationCallback = ({ operation, is_restore, error }) => {
    if (!this.mounted || !this.data) {
      if (error) this.onOperationError?.(error);
      return;
    }
    if (is_restore) {
      this.restoreOperation(operation);
      this.undo = this.undo.filter(o => o.id !== operation.id);
      this.sendNextOperation();
      return;
    }

    if (error) {
      if (operation && operation.fail_callback) {
        operation.fail_callback(error);
      } else {
        this.context.eventBus.dispatch(EVENT_BUS_TYPE.TABLE_ERROR, { error });
      }
      this.sendNextOperation();
      return;
    }

    const isAfterServerOperation = NEED_APPLY_AFTER_SERVER_OPERATION.includes(operation.op_type);
    if (isAfterServerOperation) {
      this.handleUndoRedos(operation.undo_redo_handler || { handleUndo: true }, operation);
      this.data = deepCopy(operation.apply(this.data, this.context));
      this.syncOperationOnData(operation);
      this.recordSettledRowUpdates(operation);
    }

    if (isAfterServerOperation) {
      this.context.eventBus.dispatch(EVENT_BUS_TYPE.SERVER_DATA_CHANGED);
    }
    operation.success_callback && operation.success_callback(operation);

    if (this.shouldRemoveRowAfterUpdate) {
      if (operation.op_type === OPERATION_TYPE.MODIFY_ROW) {
        this.removeRowsAfterUpdate({ [operation.row_id]: operation.row_update });
      } else if (operation.op_type === OPERATION_TYPE.MODIFY_ROWS) {
        this.removeRowsAfterUpdate(operation.id_row_updates);
      }
    }

    // need reload rows if has related formula columns
    this.serverOperator.handleReloadRows(this.data, operation, ({ reloadedRows, idRowNotExistMap, relatedColumnKeyMap }) => {
      if (!this.mounted || !this.data) return;
      if (reloadedRows.length > 0) {
        this.dataProcessor.handleReloadedRows(this.data, reloadedRows, relatedColumnKeyMap);
      }
      if (Object.keys(idRowNotExistMap).length > 0) {
        this.dataProcessor.handleNotExistRows(this.data, idRowNotExistMap);
      }
      this.context.eventBus.dispatch(EVENT_BUS_TYPE.SERVER_DATA_CHANGED);
    });

    this.sendNextOperation();
  };

  syncOperationOnData(operation) {
    this.dataProcessor.syncOperationOnData(this.data, operation, {
      collaborators: this.collaborators,
      username: this.context.getUsername(),
      tagsData: this.tagsData,
      typesData: this.typesData,
      customersData: this.customersData,
    });
  }

  // redo/undo
  handleUndoRedos(undoRedoHandler, operation) {
    const { handleUndo, asyncUndoRedo } = undoRedoHandler;
    if (handleUndo) {
      if (this.redos.length > 0) {
        this.redos = [];
      }
      if (this.undo.length > 10) {
        this.undo = this.undo.slice(-10);
      }
      if (UNDO_OPERATION_TYPE.includes(operation.op_type)) {
        this.undo.push(operation);
      }
    }
    asyncUndoRedo && asyncUndoRedo(operation);
  }

  undoOperation() {
    if (this.isReadonly || this.undo.length === 0) return;
    const lastOperation = this.undo.pop();
    const lastInvertOperation = lastOperation.invert();
    this.applyOperation(lastInvertOperation, { handleUndo: false, asyncUndoRedo: (operation) => {
      this.redos.push(lastOperation);
    } });
  }

  redoOperation() {
    if (this.isReadonly || this.redos.length === 0) return;
    let lastOperation = this.redos.pop();
    this.applyOperation(lastOperation, { handleUndo: false, asyncUndoRedo: (operation) => {
      this.undo.push(lastOperation);
    } });
  }

  restoreOperation(operation) {
    if (this.isReadonly) return;
    const restore = operation.restore();
    if (!restore) return;
    this.applyOperation(restore);
  }

  // row
  insertRow(rowData, { success_callback, fail_callback } = {}) {
    const type = OPERATION_TYPE.INSERT_ROW;
    const operation = this.createOperation({
      type,
      row_data: rowData,
      fail_callback,
      success_callback,
    });
    this.applyOperation(operation);
  }

  getEffectiveOldRowData(oldRowData, settledUpdates) {
    if (!oldRowData || !settledUpdates) return oldRowData;
    const columns = this.data?.columns || [];
    const effectiveOldRowData = { ...oldRowData };
    Object.keys(oldRowData).forEach(key => {
      const column = getColumnByKey(columns, key) || getColumnByName(columns, key);
      const normalizedKey = column ? column.key : key;
      if (Object.prototype.hasOwnProperty.call(settledUpdates, normalizedKey)) {
        effectiveOldRowData[key] = settledUpdates[normalizedKey];
      }
    });
    return effectiveOldRowData;
  }

  // Rebase queued edits on values that actually landed; undo/redo keep their own snapshots.
  rebaseOperationOldData(operation) {
    if (operation.undo_redo_handler && operation.undo_redo_handler.handleUndo === false) return;
    if (operation.op_type === OPERATION_TYPE.MODIFY_ROW) {
      operation.old_row_data = this.getEffectiveOldRowData(
        operation.old_row_data, this.settledRowUpdates[operation.row_id]);
      return;
    }
    if (operation.op_type === OPERATION_TYPE.MODIFY_ROWS) {
      const oldRowDataByRow = {};
      Object.keys(operation.id_old_row_data || {}).forEach(rowId => {
        oldRowDataByRow[rowId] = this.getEffectiveOldRowData(
          operation.id_old_row_data[rowId], this.settledRowUpdates[rowId]);
      });
      operation.id_old_row_data = oldRowDataByRow;
    }
  }

  recordSettledRowUpdates(operation) {
    let updatesByRow = null;
    if (operation.op_type === OPERATION_TYPE.MODIFY_ROW) {
      updatesByRow = { [operation.row_id]: operation.row_update };
    } else if (operation.op_type === OPERATION_TYPE.MODIFY_ROWS) {
      updatesByRow = operation.id_row_updates;
    }
    if (!updatesByRow) return;
    const columns = this.data?.columns || [];
    Object.keys(updatesByRow).forEach(rowId => {
      const updates = updatesByRow[rowId];
      if (!updates) return;
      const settledUpdates = this.settledRowUpdates[rowId] || {};
      Object.keys(updates).forEach(key => {
        const column = getColumnByKey(columns, key) || getColumnByName(columns, key);
        settledUpdates[column ? column.key : key] = updates[key];
      });
      this.settledRowUpdates[rowId] = settledUpdates;
    });
  }

  modifyRow(row_id, row_update, old_row_data, is_copy_paste, { success_callback, fail_callback } = {}) {
    const type = OPERATION_TYPE.MODIFY_ROW;
    const operation = this.createOperation({
      type,
      row_id,
      row_update,
      old_row_data,
      is_copy_paste,
      fail_callback,
      success_callback: (operation) => {
        if (operation.is_update_local) {
          this.modifyLocalRow(row_id, operation.row_update);
        }
        success_callback && success_callback();
      },
    });
    this.applyOperation(operation);
  }

  modifyRows(row_ids, id_row_updates, id_old_row_data, is_copy_paste, { fail_callback, success_callback } = {}) {
    const originalRows = getRowsByIds(this.data, row_ids);
    let valid_row_ids = [];
    let valid_id_row_updates = {};
    let valid_id_old_row_data = {};
    originalRows.forEach(row => {
      if (row && this.context.canModifyRow(row)) {
        const rowId = row._id;
        valid_row_ids.push(rowId);
        valid_id_row_updates[rowId] = id_row_updates[rowId];
        valid_id_old_row_data[rowId] = id_old_row_data[rowId];
      }
    });

    const type = OPERATION_TYPE.MODIFY_ROWS;
    const operation = this.createOperation({
      type,
      row_ids: valid_row_ids,
      id_row_updates: valid_id_row_updates,
      id_old_row_data: valid_id_old_row_data,
      is_copy_paste,
      fail_callback,
      success_callback,
    });
    this.applyOperation(operation);
  }

  deleteRow(row_id, { fail_callback, success_callback, row_data }) {
    if (!row_id) return;
    // A detail dialog can outlive its row's membership in the current view.
    const row = getRowById(this.data, row_id) || (row_data && String(row_data._id) === String(row_id) ? row_data : null);
    if (!row) return;
    if (!this.context.canDeleteRow(row)) return;
    const type = OPERATION_TYPE.DELETE_ROW;
    const operation = this.createOperation({
      type,
      row_id: row_id,
      row_data: row,
      fail_callback,
      success_callback,
    });
    this.applyOperation(operation);
  }

  deleteRows(row_ids, { fail_callback, success_callback }) {
    if (!Array.isArray(row_ids) || row_ids.length === 0) return;
    const type = OPERATION_TYPE.DELETE_ROWS;

    const valid_rows_ids = row_ids.filter((rowId) => {
      const row = getRowById(this.data, rowId);
      return row && this.context.canDeleteRow(row);
    });

    if (valid_rows_ids.length === 0) return;
    const operation = this.createOperation({
      type,
      row_ids: valid_rows_ids,
      fail_callback,
      success_callback,
    });
    this.applyOperation(operation);
  }

  deleteLocalRows(row_ids, { fail_callback, success_callback }) {
    if (!Array.isArray(row_ids) || row_ids.length === 0) return;
    const type = OPERATION_TYPE.DELETE_LOCAL_ROWS;

    const valid_rows_ids = [...new Set(row_ids)].filter((rowId) => {
      const row = getRowById(this.data, rowId);
      return Boolean(row);
    });

    if (valid_rows_ids.length === 0) return;
    const operation = this.createOperation({
      type,
      row_ids: valid_rows_ids,
      fail_callback,
      success_callback,
    });
    this.startIndex = Math.max(0, this.startIndex - valid_rows_ids.length);
    this.applyOperation(operation);
    success_callback && success_callback(operation);
  }

  reloadRows(row_ids) {
    const type = OPERATION_TYPE.RELOAD_ROWS;
    const operation = this.createOperation({
      type,
      row_ids,
    });
    this.applyOperation(operation);
  }

  lockRowViaButton(row_id, button_column_key, { success_callback, fail_callback }) {
    const type = OPERATION_TYPE.LOCK_ROW_VIA_BUTTON;
    const operation = this.createOperation({
      type,
      row_id,
      button_column_key,
      success_callback,
      fail_callback,
    });
    this.applyOperation(operation);
  }

  /**
   * @param {String} row_id target row id
   * @param {Object} updates { [column.name]: cell_value }
   * @param {Object} original_updates { [column.key]: cell_value }
   * @param {Object} old_row_data { [column.name]: cell_value }
   * @param {Object} original_old_row_data { [column.key]: cell_value }
   * @param {String} button_column_key button column key
   */
  modifyRowViaButton(row_id, updates, old_row_data, original_updates, original_old_row_data, button_column_key, { success_callback, fail_callback }) {
    const row = getRowById(this.data, row_id);
    if (!row) {
      return;
    }
    const type = OPERATION_TYPE.MODIFY_ROW_VIA_BUTTON;
    const operation = this.createOperation({
      type,
      row_id,
      updates,
      old_row_data,
      original_updates,
      original_old_row_data,
      button_column_key,
      success_callback,
      fail_callback,
    });
    this.applyOperation(operation);
  }

  modifyLocalRow(row_id, updates) {
    const type = OPERATION_TYPE.MODIFY_LOCAL_ROW;
    const operation = this.createOperation({
      type,
      row_id,
      updates
    });
    this.applyOperation(operation);
    this.removeRowsAfterUpdate({ [row_id]: updates });
  }

  modifyLocalRows(updates) {
    const type = OPERATION_TYPE.MODIFY_LOCAL_ROWS;
    const operation = this.createOperation({
      type,
      updates
    });
    this.applyOperation(operation);
    this.removeRowsAfterUpdate(updates);
  }

  removeRowsAfterUpdate(updates) {
    if (!this.mounted || !this.data || !this.shouldRemoveRowAfterUpdate) return;
    const rowIds = Object.keys(updates).filter(rowId =>
      getRowById(this.data, rowId) && this.shouldRemoveRowAfterUpdate(updates[rowId], this.data.columns)
    );
    if (rowIds.length > 0) this.context.eventBus.dispatch(EVENT_BUS_TYPE.DELETE_ROWS, rowIds);
  }

  // view
  shouldLoadRemainingRows() {
    if (!this.data?.hasMore || !this.context.getSetting('loadAllRowsOnViewChange', false)) return false;
    const { filters, basic_filters, sorts, groupbys } = this.data.view;
    return Boolean(filters?.length || basic_filters?.length || sorts?.length || groupbys?.length);
  }

  modifyFilters(filterConjunction, filters, basicFilters = []) {
    const validateViewFilters = this.context.getSetting('validateViewFilters');
    const error = isFunction(validateViewFilters) && validateViewFilters(filters);
    if (error) {
      this.context.eventBus.dispatch(EVENT_BUS_TYPE.TABLE_ERROR, { error });
      return;
    }
    const type = OPERATION_TYPE.MODIFY_FILTERS;
    const operation = this.createOperation({
      type,
      filter_conjunction: filterConjunction,
      filters,
      basic_filters: basicFilters,
      view_id: this.viewId,
      success_callback: () => {
        const isFilterComputedOnServer = this.context.getSetting('isFilterComputedOnServer', true);
        const eventName = isFilterComputedOnServer ? EVENT_BUS_TYPE.RELOAD_DATA : EVENT_BUS_TYPE.RECALCULATE_DATA;
        this.context.eventBus.dispatch(eventName);
      }
    });
    this.applyOperation(operation);
  }

  modifySorts(sorts, displaySorts = false) {
    const type = OPERATION_TYPE.MODIFY_SORTS;
    const operation = this.createOperation({
      type,
      sorts,
      view_id: this.viewId,
      success_callback: () => {
        const isSortComputedOnServer = this.context.getSetting('isSortComputedOnServer', true);
        const eventName = isSortComputedOnServer ? EVENT_BUS_TYPE.RELOAD_DATA : EVENT_BUS_TYPE.RECALCULATE_DATA;
        this.context.eventBus.dispatch(eventName);
        displaySorts && this.context.eventBus.dispatch(EVENT_BUS_TYPE.DISPLAY_SORTS);
      }
    });
    this.applyOperation(operation);
  }

  modifyLocalView(update) {
    const type = OPERATION_TYPE.MODIFY_LOCAL_VIEW;
    const operation = this.createOperation({
      type,
      update,
      view_id: this.viewId,
    });
    this.applyOperation(operation);
  }

  modifyGroupbys(groupbys) {
    const type = OPERATION_TYPE.MODIFY_GROUPBYS;
    const operation = this.createOperation({
      type, groupbys, view_id: this.viewId,
      success_callback: () => {
        if (this.shouldLoadRemainingRows()) this.context.eventBus.dispatch(EVENT_BUS_TYPE.RECALCULATE_DATA);
      },
    });
    this.applyOperation(operation);
  }

  modifyRowColor(colorbys) {
    const type = OPERATION_TYPE.MODIFY_ROW_COLOR;
    const operation = this.createOperation({
      type,
      colorbys,
      view_id: this.viewId,
    });
    this.applyOperation(operation);
  }

  modifyRowHeight(row_height) {
    const type = OPERATION_TYPE.MODIFY_ROW_HEIGHT;
    const operation = this.createOperation({
      type, row_height, view_id: this.viewId,
    });
    this.applyOperation(operation);
  }

  modifyHiddenColumns(hidden_columns) {
    const type = OPERATION_TYPE.MODIFY_HIDDEN_COLUMNS;
    const operation = this.createOperation({
      type,
      hidden_columns,
      view_id: this.viewId,
    });
    this.applyOperation(operation);
  }

  modifyViewLock(is_locked) {
    const type = OPERATION_TYPE.MODIFY_VIEW_LOCK;
    const operation = this.createOperation({
      type, is_locked, view_id: this.viewId,
    });
    this.applyOperation(operation);
  }

  modifySettings = (settings) => {
    const type = OPERATION_TYPE.MODIFY_SETTINGS;
    const operation = this.createOperation({
      type, view_id: this.viewId, settings
    });
    this.applyOperation(operation);
  };

  modifyViewType(viewId, update) {
    const type = OPERATION_TYPE.MODIFY_VIEW_TYPE;
    const operation = this.createOperation({
      type, view_id: viewId, update
    });
    this.applyOperation(operation);
  }

  // column
  insertColumn = (name, columnType, { key, data }) => {
    const operationType = OPERATION_TYPE.INSERT_COLUMN;
    const operation = this.createOperation({
      type: operationType, name, column_type: columnType, column_key: key, data
    });
    this.applyOperation(operation);
  };

  deleteColumn = (columnKey, column) => {
    const type = OPERATION_TYPE.DELETE_COLUMN;
    const operation = this.createOperation({
      type, column_key: columnKey, column,
    });
    this.applyOperation(operation);
  };

  renameColumn = (columnKey, newName, oldName) => {
    const type = OPERATION_TYPE.RENAME_COLUMN;
    const operation = this.createOperation({
      type, column_key: columnKey, new_name: newName, old_name: oldName
    });
    this.applyOperation(operation);
  };

  modifyColumnData = (columnKey, newData, oldData, { optionModifyType } = {}) => {
    const type = OPERATION_TYPE.MODIFY_COLUMN_DATA;
    const operation = this.createOperation({
      type, column_key: columnKey, new_data: newData, old_data: oldData, option_modify_type: optionModifyType
    });
    this.applyOperation(operation);
  };

  modifyColumnWidth = (columnKey, newWidth) => {
    const type = OPERATION_TYPE.MODIFY_COLUMN_WIDTH;
    const column = getColumnByKey(this.data.columns, columnKey);
    const operation = this.createOperation({
      type, column_key: columnKey, new_width: newWidth, old_width: column.width
    });
    this.applyOperation(operation);
  };

  modifyColumnOrder = (sourceColumnKey, targetColumnKey) => {
    const type = OPERATION_TYPE.MODIFY_COLUMN_ORDER;
    const { columns_keys } = this.data.view;
    const targetColumnIndex = columns_keys.indexOf(targetColumnKey);
    let newColumnsKeys = columns_keys.slice(0);
    newColumnsKeys = newColumnsKeys.filter(key => key !== sourceColumnKey);
    newColumnsKeys.splice(targetColumnIndex, 0, sourceColumnKey);
    const operation = this.createOperation({
      type, view_id: this.viewId, new_columns_keys: newColumnsKeys, old_columns_keys: columns_keys
    });
    this.applyOperation(operation);
  };

  modifyLocalColumnData(column_key, new_data, old_data) {
    const type = OPERATION_TYPE.MODIFY_LOCAL_COLUMN_DATA;
    const operation = this.createOperation({
      type,
      column_key,
      new_data,
      old_data,
    });
    this.applyOperation(operation);
  }

  searchRows(value) {
    const type = OPERATION_TYPE.SEARCH_ROWS;
    const operation = this.createOperation({
      type,
      value,
    });
    this.applyOperation(operation);
  }

}

export default Store;

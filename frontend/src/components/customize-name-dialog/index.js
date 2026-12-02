import { useCallback, useMemo, useState } from 'react';
import { Modal, ModalBody, ModalFooter, Alert, Input, Button } from 'reactstrap';
import { gettext } from '@/constants';
import { isEnter } from '@/utils/hotkey';
import { Utils } from '@/utils/utils';
import { validateName } from '@/utils/validate';
import ModalHeader from '../modal-header';

const CustomizeNameDialog = ({
  title,
  value: oldValue,
  onToggle,
  onSubmit,
}) => {
  const [value, setValue] = useState(oldValue || '');
  const [isSubmitting, setSubmitting] = useState(false);
  const [errorMessage, setErrorMessage] = useState('');
  const isSubmitDisabled = useMemo(() => {
    const validValue = value.trim();
    if (!validValue || validValue === oldValue) return true;
    return isSubmitting;
  }, [value, isSubmitting, oldValue]);

  const onValueChange = useCallback((event) => {
    const newValue = event.target.value;
    setValue(newValue);
  }, []);

  const handleSubmit = useCallback(() => {
    setSubmitting(true);
    const { isValid, message } = validateName(value);
    if (!isValid) {
      setErrorMessage(message);
      setSubmitting(false);
      return;
    }
    onSubmit(message).then(() => {
      onToggle();
    }).catch(error => {
      const errorMessage = Utils.getErrorMsg(error);
      setErrorMessage(errorMessage);
      setSubmitting(false);
    });
  }, [value, onSubmit, onToggle]);

  const onKeyDown = useCallback((event) => {
    if (isSubmitDisabled || event.nativeEvent.isComposing || !isEnter(event)) return;
    event.preventDefault();
    handleSubmit();
  }, [isSubmitDisabled, handleSubmit]);

  return (
    <Modal isOpen={true} autoFocus={false} toggle={onToggle}>
      <ModalHeader toggle={onToggle}>{title || gettext('New')}</ModalHeader>
      <ModalBody>
        <Input
          value={value}
          autoFocus
          onChange={onValueChange}
          onKeyDown={onKeyDown}
        />
        {errorMessage && <Alert color='danger' className="mt-2">{errorMessage}</Alert>}
      </ModalBody>
      <ModalFooter>
        <Button color="secondary" onClick={onToggle}>{gettext('Cancel')}</Button>
        <Button color="primary" disabled={isSubmitDisabled} onClick={handleSubmit}>
          {isSubmitting ? gettext('Submitting...') : gettext('Submit')}
        </Button>
      </ModalFooter>
    </Modal>
  );
};

export default CustomizeNameDialog;

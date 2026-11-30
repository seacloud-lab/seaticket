# Copyright (c) 2012-2016 Seafile Ltd.
from django.conf import settings
from django.core.cache import cache
from django.core.files.storage import default_storage
from django.utils.module_loading import import_string
from urllib.parse import quote

from seahub.avatar.settings import AVATAR_DEFAULT_URL, AVATAR_CACHE_TIMEOUT,\
    AVATAR_DEFAULT_SIZE, \
    AVATAR_DEFAULT_NON_REGISTERED_URL, AUTO_GENERATE_GROUP_AVATAR_SIZES, \
    AVATAR_FILE_STORAGE, APP_AVATAR_DEFAULT_URL

cached_funcs = set()

def get_cache_key(user_or_username, size, prefix):
    """
    Returns a cache key consisten of a username and image size.
    """
    from seahub.base.accounts import User
    if isinstance(user_or_username, User):
        user_or_username = user_or_username.username
    return '%s_%s_%s' % (prefix, quote(user_or_username), size)

def get_grp_cache_key(group_id, size):
    """
    Returns a cache key consisten of a group id and iamge size.
    """
    return 'Group__%s_%s' % (group_id, size)

def cache_result(func):
    """
    Decorator to cache the result of functions that take a ``user`` and a
    ``size`` value.
    """
    def cache_set(key, value):
        cache.set(key, value, AVATAR_CACHE_TIMEOUT)
        return value

    def cached_func(user, size=AVATAR_DEFAULT_SIZE):
        prefix = func.__name__
        cached_funcs.add(prefix)
        key = get_cache_key(user, size, prefix=prefix)
        return cache.get(key) or cache_set(key, func(user, size))
    return cached_func

def invalidate_cache(user, size=None):
    """
    Function to be called when saving or changing an user's avatars.
    """
    sizes = {AVATAR_DEFAULT_SIZE}
    if size is not None:
        sizes.add(size)
    for prefix in cached_funcs:
        for size in sizes:
            cache.delete(get_cache_key(user, size, prefix))

def invalidate_group_cache(group_id, size=None):
    """
    Function to be called when saving or changing an user's avatars.
    """
    sizes = set(AUTO_GENERATE_GROUP_AVATAR_SIZES)
    if size is not None:
        sizes.add(size)
    for size in sizes:
        cache.delete(get_grp_cache_key(group_id, size))
            
def get_default_avatar_url():
    base_url = getattr(settings, 'MEDIA_URL', '')
    # Don't use base_url if the default avatar url starts with http:// of https://
    if AVATAR_DEFAULT_URL.startswith('http://') or AVATAR_DEFAULT_URL.startswith('https://'):
        return AVATAR_DEFAULT_URL
    # We'll be nice and make sure there are no duplicated forward slashes
    ends = base_url.endswith('/')
    begins = AVATAR_DEFAULT_URL.startswith('/')
    if ends and begins:
        base_url = base_url[:-1]
    elif not ends and not begins:
        return '%s/%s' % (base_url, AVATAR_DEFAULT_URL)
    return '%s%s' % (base_url, AVATAR_DEFAULT_URL)


def get_app_default_avatar_url():
    base_url = getattr(settings, 'MEDIA_URL', '')
    # Don't use base_url if the default avatar url starts with http:// of https://
    if APP_AVATAR_DEFAULT_URL.startswith('http://') or APP_AVATAR_DEFAULT_URL.startswith('https://'):
        return AVATAR_DEFAULT_URL
    # We'll be nice and make sure there are no duplicated forward slashes
    ends = base_url.endswith('/')
    begins = APP_AVATAR_DEFAULT_URL.startswith('/')
    if ends and begins:
        base_url = base_url[:-1]
    elif not ends and not begins:
        return '%s/%s' % (base_url, APP_AVATAR_DEFAULT_URL)
    return '%s%s' % (base_url, APP_AVATAR_DEFAULT_URL)


def get_default_avatar_non_registered_url():
    base_url = getattr(settings, 'MEDIA_URL', '')
    # Don't use base_url if the default avatar url starts with http:// of https://
    if AVATAR_DEFAULT_NON_REGISTERED_URL.startswith('http://') or AVATAR_DEFAULT_NON_REGISTERED_URL.startswith('https://'):
        return AVATAR_DEFAULT_NON_REGISTERED_URL
    # We'll be nice and make sure there are no duplicated forward slashes
    ends = base_url.endswith('/')
    begins = AVATAR_DEFAULT_NON_REGISTERED_URL.startswith('/')
    if ends and begins:
        base_url = base_url[:-1]
    elif not ends and not begins:
        return '%s/%s' % (base_url, AVATAR_DEFAULT_NON_REGISTERED_URL)
    return '%s%s' % (base_url, AVATAR_DEFAULT_NON_REGISTERED_URL)
    
    
def get_primary_avatar(user, size=AVATAR_DEFAULT_SIZE):
    from seahub.base.accounts import User
    if not isinstance(user, User):
        try:
            user = User.objects.get(email=user)
        except User.DoesNotExist:
            return None

    try:
        # Order by -primary first; this means if a primary=True avatar exists
        # it will be first, and then ordered by date uploaded, otherwise a
        # primary=False avatar will be first.  Exactly the fallback behavior we
        # want.
        from seahub.avatar.models import Avatar
        avatar = Avatar.objects.filter(emailuser=user.email, primary=1)[0]
    except IndexError:
        avatar = None
    if avatar:
        if not avatar.thumbnail_exists(size):
            avatar.create_thumbnail(size)
    return avatar

def get_avatar_file_storage():
    """Get avatar file storage, defaults to file system storage.
    """
    # file system storage
    if not AVATAR_FILE_STORAGE:
        return default_storage
    # database storage 
    elif AVATAR_FILE_STORAGE == 'seahub.base.database_storage.DatabaseStorage':
        dbs_options = {
            'table': 'avatar_uploaded',
            'base_url': '/image-view/',
            'name_column': 'filename',
            'data_column': 'data',
            'size_column': 'size',
            }
        return import_string(AVATAR_FILE_STORAGE)(options=dbs_options)
    # oss storage
    elif AVATAR_FILE_STORAGE == 'django_oss_storage.backends.OssStorage':
        storage = import_string(AVATAR_FILE_STORAGE)()
        storage.location = ''
        return storage
    # S3 storage
    elif AVATAR_FILE_STORAGE == 'django_s3_storage.storage.S3Storage':
        s3_kwargs = {
            'AWS_S3_MAX_AGE_SECONDS'.lower(): 60 * 60 * 24,
            'AWS_S3_BUCKET_AUTH'.lower(): False,
        }
        if getattr(settings, 'S3_ENDPOINT_URL', ''):
            s3_kwargs['AWS_S3_ENDPOINT_URL'.lower()] = settings.S3_ENDPOINT_URL
        if getattr(settings, 'S3_REGION', ''):
            s3_kwargs['AWS_REGION'.lower()] = settings.S3_REGION
        if getattr(settings, 'S3_ACCESS_KEY_ID', ''):
            s3_kwargs['AWS_ACCESS_KEY_ID'.lower()] = settings.S3_ACCESS_KEY_ID
        if getattr(settings, 'S3_SECRET_ACCESS_KEY', ''):
            s3_kwargs['AWS_SECRET_ACCESS_KEY'.lower()] = settings.S3_SECRET_ACCESS_KEY
        if getattr(settings, 'S3_BUCKET_NAME', ''):
            s3_kwargs['AWS_S3_BUCKET_NAME'.lower()] = settings.S3_BUCKET_NAME
        storage = import_string(AVATAR_FILE_STORAGE)(**s3_kwargs)
        return storage
    #
    else:
        return import_string(AVATAR_FILE_STORAGE)()

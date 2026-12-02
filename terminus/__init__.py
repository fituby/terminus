import os

__version__ = os.environ.get('TERMINUS_VERSION', '').strip() or 'dev'

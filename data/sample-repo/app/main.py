from app.settings import SETTINGS
from app.payments import charge

def home():
    return {'service': 'ci-mergebase', 'env': SETTINGS['env']}

def pay(amount):
    return charge(amount)

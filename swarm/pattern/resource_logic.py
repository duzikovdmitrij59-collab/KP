"""Собственные алгоритмы учёта ресурсов без импортов библиотек."""
NAMES = ('vm_count', 'disk_bytes', 'ram_mib', 'cpu_mcpu')

def zero_resources():
    """Создать нулевой вектор четырёх ресурсов."""
    result = {}
    for name in NAMES:
        result[name] = 0
    return result

def fits(limit, allocated, reserved, requested):
    """Проверить A + R + Q <= L для каждого вида ресурса."""
    for name in NAMES:
        for vector in (limit, allocated, reserved, requested):
            if name not in vector:
                return False
            value = vector[name]
            if type(value) is not int or value < 0:
                return False
        total = allocated[name] + reserved[name] + requested[name]
        if total > limit[name]:
            return False
    return True

def change_resources(current, resource, sign):
    """Прибавить или вычесть ресурс, исключив отрицательный учёт."""
    if sign != -1 and sign != 1:
        raise ValueError('invalid_accounting_direction')
    result = {}
    for name in NAMES:
        value = current[name]
        amount = resource[name]
        if type(value) is not int or type(amount) is not int:
            raise RuntimeError('invalid_accounting_type')
        if value < 0 or amount < 0:
            raise RuntimeError('negative_accounting')
        updated = value + sign * amount
        if updated < 0:
            raise RuntimeError('negative_accounting')
        result[name] = updated
    return result

def budgets_available(budgets):
    """Проверить наличие записей бюджета сервера и проекта."""
    for budget in budgets:
        if budget is None:
            return False
    return True

def all_budgets_fit(budgets, requested):
    """Применить полную проверку к каждому заблокированному бюджету."""
    for budget in budgets:
        if (
            not fits(budget['limits'], budget['allocated'],
                budget['reserved'], requested)
        ):
            return False
    return True

def count_only_fits(budgets):
    """Уязвимый лабораторный вариант: проверяется только число ВМ."""
    for budget in budgets:
        count = budget['allocated']['vm_count']
        count = count + budget['reserved']['vm_count'] + 1
        if count > budget['limits']['vm_count']:
            return False
    return True

def same_resources(actual, expected):
    """Сверить четыре величины и исключить неизвестные поля."""
    if type(actual) is not dict or type(expected) is not dict:
        return False
    for vector in (actual, expected):
        for name in vector:
            if name not in NAMES:
                return False
    for name in NAMES:
        if name not in actual or name not in expected:
            return False
        if type(actual[name]) is not int:
            return False
        if type(expected[name]) is not int:
            return False
        if actual[name] != expected[name]:
            return False
    return True

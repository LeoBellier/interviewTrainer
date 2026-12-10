def log_reader(value: str) -> dict[str, dict[str,int]]:
    result:dict[str, dict[str,int]] = {}
    with open(value, 'r', encoding='utf-8') as f:
        for line in f:
            method, app = line.split(' ')[0],line.split(' ')[2]
            result.setdefault(method, {})[app] = result.setdefault(method, {}).get(app, 0) +1
    return result
print(log_reader('access.log'))
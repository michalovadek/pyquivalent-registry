### Side A language

r

### Side A code

```r
library(fixest)
function(data) broom::tidy(feols(y ~ x1 + x2 | unit + period, data, vcov = ~unit))
```

### Side B language

python

### Side B code

```python
import pyfixest as pf


def run(data):
    return pf.feols("y ~ x1 + x2 | unit + period", data, vcov={"CRV1": "unit"}).tidy()
```

### Data

panel/v1

### Sizes (rows)

- [ ] 1,000
- [x] 10,000
- [x] 100,000
- [ ] 1,000,000

### Operating systems

- [x] linux
- [ ] windows
- [ ] macos

### Advanced settings (TOML)

_No response_

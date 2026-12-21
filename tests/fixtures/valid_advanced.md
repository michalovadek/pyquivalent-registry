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

- [x] 10,000

### Operating systems

- [x] linux
- [x] windows

### Advanced settings (TOML)

```toml
description = "Two-way fixed effects."

[a]
packages = ["fixest@0.12.1", "broom"]
threads = 2

[b]
packages = ["pyfixest==0.30.0"]
frame = "polars"

[data.params]
periods = 6

[compare]
keys = ["term"]
```
